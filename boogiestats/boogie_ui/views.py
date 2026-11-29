import datetime
import itertools
from collections import defaultdict
from http.client import OK, UNAUTHORIZED

import sentry_sdk
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models import Count, Q, Sum
from django.db.models.functions import Lower
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.template.response import TemplateResponse
from django.urls import reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import generic
from django.views.decorators.http import require_POST
from formset.views import FormViewMixin, IncompleteSelectResponseMixin
from redis import ResponseError
from redis.commands.search.query import Query

from boogiestats.boogie_api.choices import IdentityProvider
from boogiestats.boogie_api.models import GSStatus, Player, PlayerIdentity, Score, Song
from boogiestats.boogie_api.utils import (
    get_chart_info,
    get_pack_info,
    get_redis,
    set_sentry_user,
)
from boogiestats.boogie_ui.forms import (
    AccountSetupForm,
    AddIdentityForm,
    EditPlayerForm,
)
from boogiestats.boogie_ui.turnstile import verify_turnstile
from boogiestats.boogiestats.exceptions import Managed404Error

ENTRIES_PER_PAGE = 30
CALENDAR_VALUES = (1, 10, 15, 20, 25, 30, 35, 40, 50, 60)
EXTRA_CALENDAR_VALUES = (100,)

STEPS_TYPE_MAPPING = {"dance-single": "Singles", "dance-double": "Doubles", "dance-couple": "Couples"}
STEPS_TYPE_ORDER = defaultdict(lambda: 999)
STEPS_TYPE_ORDER.update({"dance-single": 0, "dance-double": 1})
DIFF_ORDER = defaultdict(lambda: 999)
DIFF_ORDER.update({"Beginner": 0, "Easy": 1, "Medium": 2, "Hard": 3, "Challenge": 4, "Edit": 5})

SOCIAL_LINKS = {
    "twitch_handle": "https://twitch.tv/{handle}",
    "youtube_handle": "https://www.youtube.com/@{handle}",
    "twitter_x_handle": "https://x.com/{handle}",
}
CUSTOM_SOCIAL_LINKS = {
    "bokutachi_handle": "https://boku.tachi.ac/u/{handle}",
    "kamaitachi_handle": "https://kamai.tachi.ac/u/{handle}",
    "bluesky_handle": "https://bsky.app/profile/{handle}",
}


def diff_sort_key(x):
    return STEPS_TYPE_ORDER[x["steps_type"]], int(x["diff_number"]), DIFF_ORDER[x["diff"]]


def form_errors_to_messages(request, form):
    for errors in form.errors.values():
        for error in errors:
            messages.error(request, error, extra_tags="alert-danger")


class RequireAuthForPaginationMixin:
    def dispatch(self, request, *args, **kwargs):
        page_num = int(request.GET.get("page", 1))
        limit = settings.BS_PAGES_FOR_ANONYMOUS
        if limit and page_num > limit and not request.user.is_authenticated:
            return redirect(f"{reverse('login')}?next={request.path}?page={page_num}")

        return super().dispatch(request, *args, **kwargs)


class LeaderboardSourceMixin:
    @property
    def lb_source(self):
        if self.request.COOKIES.get("bs_leaderboard") == "ex":
            return "ex"
        else:
            return "itg"

    @property
    def lb_attribute(self):
        return f"{self.lb_source}_score"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["lb_display_name"] = self.lb_source.upper()
        context["lb_attribute"] = self.lb_attribute
        context["highscore_attribute"] = f"{self.lb_source}_highscore"

        return context


def set_stars_from_top_scores(context, scores, prefix=""):
    context[f"{prefix}one_star"] = scores.filter(is_itg_top=True, itg_score__gte=9600, itg_score__lt=9800).count()
    context[f"{prefix}two_stars"] = scores.filter(is_itg_top=True, itg_score__gte=9800, itg_score__lt=9900).count()
    context[f"{prefix}three_stars"] = scores.filter(is_itg_top=True, itg_score__gte=9900, itg_score__lt=10000).count()
    context[f"{prefix}four_stars"] = scores.filter(is_itg_top=True, itg_score=10000).count()
    context[f"{prefix}five_stars"] = scores.filter(is_ex_top=True, ex_score=10000).count()


def set_stars_from_all_scores(context, scores, prefix=""):
    context[f"{prefix}one_star"] = scores.filter(itg_score__gte=9600, itg_score__lt=9800).count()
    context[f"{prefix}two_stars"] = scores.filter(itg_score__gte=9800, itg_score__lt=9900).count()
    context[f"{prefix}three_stars"] = scores.filter(itg_score__gte=9900, itg_score__lt=10000).count()
    # empirically `gte` is faster than equality for calculating four stars from all given scores
    context[f"{prefix}four_stars"] = scores.filter(itg_score__gte=10000).count()
    context[f"{prefix}five_stars"] = scores.filter(ex_score=10000).count()


def set_stars_from_player(context, player, prefix=""):
    context[f"{prefix}one_star"] = player.one_star
    context[f"{prefix}two_stars"] = player.two_stars
    context[f"{prefix}three_stars"] = player.three_stars
    context[f"{prefix}four_stars"] = player.four_stars
    context[f"{prefix}five_stars"] = player.five_stars


class IndexView(LeaderboardSourceMixin, generic.ListView):
    template_name = "boogie_ui/index.html"
    context_object_name = "latest_scores"

    def get_queryset(self):
        return Score.objects.order_by("-submission_date").select_related("song", "player")[:5]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        context["n_songs"] = Song.objects.count()
        context["n_scores"] = Score.objects.count()
        context["n_players"] = Player.objects.count()
        context["recent_activity"] = Player.objects.order_by("-latest_score__submission_date").select_related(
            "latest_score", "latest_score__song"
        )[:5]

        return context


class ScoreListView(RequireAuthForPaginationMixin, LeaderboardSourceMixin, generic.ListView):
    template_name = "boogie_ui/scores.html"
    context_object_name = "scores"
    paginate_by = ENTRIES_PER_PAGE

    def get_queryset(self):
        return Score.objects.order_by("-submission_date").prefetch_related("song", "player")


class PlayersListView(generic.ListView):
    template_name = "boogie_ui/players.html"
    context_object_name = "players"
    paginate_by = ENTRIES_PER_PAGE

    def get_queryset(self):
        return Player.objects.filter(name__icontains=self._get_user_query()).order_by("id")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(
            {
                "user_query": self._get_user_query(),
            }
        )

        return context

    def _get_user_query(self):
        return self.request.GET.get("q", "")


class PlayersByNameListView(PlayersListView):
    def get_queryset(self):
        return Player.objects.filter(name__icontains=self._get_user_query()).order_by(Lower("name"))


class PlayersByMachineTagListView(PlayersListView):
    def get_queryset(self):
        return Player.objects.filter(name__icontains=self._get_user_query()).order_by(Lower("machine_tag"))


class PlayersByScoresListView(PlayersListView):
    def get_queryset(self):
        return Player.objects.filter(name__icontains=self._get_user_query()).order_by("-num_scores")


class PlayersByQuadsListView(PlayersListView):
    def get_queryset(self):
        return Player.objects.filter(name__icontains=self._get_user_query()).order_by("-four_stars", "id")


class PlayersByQuintsListView(PlayersListView):
    def get_queryset(self):
        return Player.objects.filter(name__icontains=self._get_user_query()).order_by("-five_stars", "id")


class PlayersBySongsListView(PlayersListView):
    def get_queryset(self):
        return Player.objects.filter(name__icontains=self._get_user_query()).order_by("-num_songs", "id")


def plays_to_class(plays):
    class_suffix = 0
    for mapping in CALENDAR_VALUES + EXTRA_CALENDAR_VALUES:
        if plays >= mapping:
            class_suffix = mapping

    return f"min-plays-{class_suffix}"


class PlayerScoresByDayView(LeaderboardSourceMixin, generic.ListView):
    template_name = "boogie_ui/scores_by_day.html"
    context_object_name = "scores"
    paginate_by = ENTRIES_PER_PAGE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        player_id = self.kwargs["player_id"]
        player = Player.get_or_404(id=player_id)
        day = datetime.date.fromisoformat(self.kwargs["day"])
        scores = player.scores.filter(submission_day=day)
        context["day"] = day
        context["player"] = player
        context["num_scores"] = scores.count()
        context["num_charts_played"] = scores.values("song").distinct().count()
        set_stars_from_top_scores(context, scores)
        context.update(
            fantastics_plus=0,
            fantastics=0,
            excellents=0,
            greats=0,
            decents=0,
            way_offs=0,
            misses=0,
            steps_hit=0,
        )

        if context["num_scores"]:
            sums = scores.aggregate(
                fantastics_plus=Sum("fantastics_plus"),
                fantastics=Sum("fantastics"),
                excellents=Sum("excellents"),
                greats=Sum("greats"),
                decents=Sum("decents"),
                way_offs=Sum("way_offs"),
                misses=Sum("misses"),
            )
            context["steps_hit"] = sum(sums.values()) - sums["misses"]
            context["total_steps"] = sum(sums.values())
            context.update(sums)

        return context

    def get_queryset(self):
        player_id = self.kwargs["player_id"]
        player = Player.get_or_404(id=player_id)
        day = datetime.date.fromisoformat(self.kwargs["day"])
        scores = player.scores.filter(submission_day=day)

        return scores.order_by("-submission_date").prefetch_related("song")


class PlayerScoresTodayView(generic.RedirectView):
    def get_redirect_url(self, *args, **kwargs):
        return reverse(
            "player_scores_by_day", kwargs={"player_id": self.kwargs["player_id"], "day": datetime.date.today()}
        )


def set_calendar(context, start_date, end_date, played_days):
    calendar_days = list(
        {"class": "min-plays-0", "plays": 0, "day": start_date + datetime.timedelta(days=i)}
        for i in range((end_date - start_date).days + 1)
    )
    for day in played_days:
        day_index = (day["submission_day"] - start_date).days
        plays = day["plays"]
        calendar_days[day_index]["plays"] = plays
        calendar_days[day_index]["class"] = plays_to_class(plays)

    # sometimes it looks better to repeat the month at both ends
    num_months = 13 if start_date.day > 4 else 12
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    months_iterator = itertools.cycle(months)
    for _ in range(start_date.month - 1):
        next(months_iterator)

    context.update(
        {
            "start_date": start_date,
            "skip_days_range": range(start_date.timetuple().tm_wday),
            "calendar_days": calendar_days,
            "months": list(next(months_iterator) for _ in range(num_months)),
            "days": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
            "calendar_legend": tuple(
                [("0", "min-plays-0")] + [(f"{number}+", f"min-plays-{number}") for number in CALENDAR_VALUES]
            ),
        }
    )


class PlayerView(RequireAuthForPaginationMixin, LeaderboardSourceMixin, generic.ListView):
    template_name = "boogie_ui/player.html"
    context_object_name = "scores"
    paginate_by = ENTRIES_PER_PAGE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        player_id = self.kwargs["player_id"]
        player = Player.get_or_404(id=player_id)
        context["player"] = player
        context["rivals"] = player.rivals.all()
        context["rival_of"] = Player.objects.filter(rivals=player_id).order_by("id")
        set_stars_from_player(context, player)

        today = datetime.date.today()
        a_year_ago = today - datetime.timedelta(days=365)  # today.replace(year=today.year - 1) fails for leap years
        played_days = (
            player.scores.values("submission_day")
            .filter(submission_day__gte=a_year_ago)
            .annotate(plays=Count("submission_day"))
            .all()
        )
        set_calendar(context, a_year_ago, today, played_days)

        if hasattr(self.request.user, "player"):
            context["is_rival"] = self.request.user.player.rivals.filter(id=player_id).exists()

        context["wrapped_years"] = range(player.join_date.year, today.year + 1)

        context["social_links"] = self._get_social_links(player, SOCIAL_LINKS)
        context["custom_social_links"] = self._get_social_links(player, CUSTOM_SOCIAL_LINKS)

        context["num_gs_failed"] = player.scores.filter(gs_status=GSStatus.ERROR).count()
        context["num_gs_skipped"] = player.scores.filter(gs_status=GSStatus.SKIPPED).count()

        return context

    def _get_social_links(self, player, mapper):
        return {
            handle.removesuffix("_handle").replace("_", "-"): (
                getattr(player, handle),
                link_template.format(handle=getattr(player, handle)),
            )
            for handle, link_template in mapper.items()
            if getattr(player, handle)
        }

    def get_queryset(self):
        player_id = self.kwargs["player_id"]

        return Score.objects.filter(player__id=player_id).order_by("-id").prefetch_related("song")


class PlayerHighscoresView(PlayerView):
    def get_queryset(self):
        player_id = self.kwargs["player_id"]
        player = Player.get_or_404(id=player_id)

        return (
            player.scores.filter(**{f"is_{self.lb_source}_top": True})
            .order_by(f"-{self.lb_attribute}")
            .prefetch_related("song")
        )


class PlayerMostPlayedView(PlayerView):
    def get_queryset(self):
        return None

    def get_context_data(self, **kwargs):
        self.paginate_by = None  # automatic pagination fails, we do it manually in this case because of aggregation
        context = super().get_context_data(**kwargs)

        player = context["player"]
        songs_by_plays = player.scores.values("song").annotate(num_scores=Count("song")).order_by("-num_scores")
        paginator, page, songs_by_plays_page, is_paginated = self.paginate_queryset(songs_by_plays, ENTRIES_PER_PAGE)

        songs = [song["song"] for song in songs_by_plays_page]
        songs_plays = {song["song"]: song["num_scores"] for song in songs_by_plays_page}
        scores = player.scores.filter(**{f"is_{self.lb_source}_top": True, "song__hash__in": songs}).prefetch_related(
            "song"
        )

        scores = sorted(scores, key=lambda x: songs.index(x.song.hash))
        for score in scores:
            setattr(score, "num_scores", songs_plays[score.song.hash])

        context.update(
            {
                "paginator": paginator,
                "page_obj": page,
                "is_paginated": is_paginated,
                "scores": scores,
            }
        )
        return context


class PlayerGSFailedView(PlayerView):
    def get_queryset(self):
        player_id = self.kwargs["player_id"]
        player = Player.get_or_404(id=player_id)

        return player.scores.filter(gs_status=GSStatus.ERROR).order_by("-id").prefetch_related("song")


class PlayerGSSkippedView(PlayerView):
    def get_queryset(self):
        player_id = self.kwargs["player_id"]
        player = Player.get_or_404(id=player_id)

        return player.scores.filter(gs_status=GSStatus.SKIPPED).order_by("-id").prefetch_related("song")


class PlayerStatsView(generic.base.TemplateView):
    template_name = "boogie_ui/player_stats.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        player_id = self.kwargs["player_id"]
        player = Player.get_or_404(id=player_id)
        context["player"] = player
        set_stars_from_player(context, player)

        return context


class VersusView(LoginRequiredMixin, LeaderboardSourceMixin, generic.ListView):
    login_url = "/login/"
    template_name = "boogie_ui/versus.html"

    def sort_key(self, x):
        return getattr(x[0], self.lb_attribute)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        p1, p2 = self.get_players()
        p1_scores_qs = (
            p1.scores.filter(**{f"is_{self.lb_source}_top": True}).order_by("-itg_score").all().select_related("song")
        )
        p2_scores_qs = p2.scores.filter(
            **{f"is_{self.lb_source}_top": True}, song__hash__in=[score.song_id for score in p1_scores_qs]
        )
        p2_scores_dict = {score.song_id: score for score in p2_scores_qs}
        scores = sorted(
            [
                (p1_score, p2_scores_dict[p1_score.song_id])
                for p1_score in p1_scores_qs
                if p1_score.song_id in p2_scores_dict
            ],
            key=self.sort_key,
            reverse=True,
        )
        paginator, page, score_page, is_paginated = self.paginate_queryset(scores, ENTRIES_PER_PAGE)

        context["p1_wins"] = sum(
            (1 for x in scores if getattr(x[0], self.lb_attribute) > getattr(x[1], self.lb_attribute))
        )
        set_stars_from_player(context, p1, prefix="p1_")

        context["p2_wins"] = sum(
            (1 for x in scores if getattr(x[0], self.lb_attribute) < getattr(x[1], self.lb_attribute))
        )
        set_stars_from_player(context, p2, prefix="p2_")

        context["ties"] = len(scores) - context["p1_wins"] - context["p2_wins"]
        context["common_charts"] = len(scores)

        context.update(
            {
                "paginator": paginator,
                "page_obj": page,
                "is_paginated": is_paginated,
                "scores": score_page,
                "p1": p1,
                "p2": p2,
            }
        )

        return context

    def get_players(self):
        p1 = Player.get_or_404(id=self.kwargs["p1"])
        p2 = Player.get_or_404(id=self.kwargs["p2"])
        return p1, p2

    def get_queryset(self):
        return None


class VersusByDifferenceView(VersusView):
    def sort_key(self, x):
        return getattr(x[0], self.lb_attribute) - getattr(x[1], self.lb_attribute)


class SongView(RequireAuthForPaginationMixin, LeaderboardSourceMixin, generic.ListView):
    template_name = "boogie_ui/song.html"
    context_object_name = "scores"
    paginate_by = ENTRIES_PER_PAGE

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        song_hash = self.kwargs["song_hash"]
        song = Song.get_or_404(hash=song_hash)
        context["song"] = song
        if hasattr(self.request.user, "player"):
            player = self.request.user.player
            context["my_scores"] = Score.objects.filter(song__hash=song_hash, player=player).count()
            context["rival_scores"] = Score.objects.filter(
                Q(player__in=player.rivals.all()) | Q(player=player),
                song__hash=song_hash,
                **{f"is_{self.lb_source}_top": True},
            ).count()

        if player_id := self.kwargs.get("player_id"):
            context["player"] = Player.get_or_404(id=player_id)

        if chart_info := song.chart_info:
            diffs_hashes = chart_info["diffs"]
            diffs = [get_chart_info(x) for x in diffs_hashes]
            context["packs"] = sorted(chart_info["packs"])
            diffs = sorted(
                diffs,
                key=diff_sort_key,
            )
            diffs_playcounts = {song.hash: song.number_of_scores for song in Song.objects.filter(hash__in=diffs_hashes)}
            diffs_split = defaultdict(list)
            for diff in diffs:
                steps_type_name = STEPS_TYPE_MAPPING.get(diff["steps_type"], diff["steps_type"])
                diff["number_of_scores"] = diffs_playcounts.get(diff["hash"], 0)
                diffs_split[steps_type_name].append(diff)
            context["diffs_split"] = dict(diffs_split)

        return context

    def get_queryset(self):
        song_hash = self.kwargs["song_hash"]
        return (
            Score.objects.filter(song__hash=song_hash)
            .order_by(f"-{self.lb_attribute}", "submission_date")
            .select_related("song", "player")
        )


class SongByDateView(SongView):
    def get_queryset(self):
        song_hash = self.kwargs["song_hash"]
        return (
            Score.objects.filter(song__hash=song_hash)
            .order_by("-submission_date", f"-{self.lb_attribute}")
            .select_related("song", "player")
        )


class ScoreView(LeaderboardSourceMixin, generic.DetailView):
    template_name = "boogie_ui/score.html"
    model = Score


class SongHighscoresView(SongView):
    def get_queryset(self):
        song_hash = self.kwargs["song_hash"]
        return (
            Score.objects.filter(song__hash=song_hash)
            .filter(**{f"is_{self.lb_source}_top": True})
            .order_by(f"-{self.lb_attribute}", "submission_date")
            .select_related("song", "player")
        )


class SongByPlayerView(SongView):
    def get_queryset(self):
        song_hash = self.kwargs["song_hash"]
        return (
            Score.objects.filter(song__hash=song_hash, player_id=self.kwargs["player_id"])
            .order_by(f"-{self.lb_attribute}", "submission_date")
            .select_related("song", "player")
        )


class SongByRivalsView(SongView):
    def get_queryset(self):
        player = Player.objects.get(id=self.kwargs["player_id"])
        song_hash = self.kwargs["song_hash"]
        return (
            Score.objects.filter(song__hash=song_hash)
            .filter(Q(player__in=player.rivals.all()) | Q(player=player), **{f"is_{self.lb_source}_top": True})
            .order_by(f"-{self.lb_source}_score", "submission_date", "id")
            .all()
            .select_related("song", "player")
        )


class SongsListView(RequireAuthForPaginationMixin, LeaderboardSourceMixin, generic.ListView):
    template_name = "boogie_ui/songs.html"
    context_object_name = "songs"
    paginate_by = ENTRIES_PER_PAGE

    def get_queryset(self):
        return Song.objects.order_by("-number_of_scores").prefetch_related(
            f"{self.lb_source}_highscore",
            f"{self.lb_source}_highscore__player",
        )


class SongsByPlayersListView(SongsListView):
    def get_queryset(self):
        return Song.objects.order_by("-number_of_players").prefetch_related(
            f"{self.lb_source}_highscore", f"{self.lb_source}_highscore__player"
        )


class SuccessMessageExtraTagsMixin:
    success_message = ""
    success_message_extra_tags = ""

    def form_valid(self, form):
        response = super().form_valid(form)
        success_message = self.get_success_message(form.cleaned_data)
        if success_message:
            messages.success(self.request, success_message, extra_tags=self.success_message_extra_tags)
        return response

    def get_success_message(self, cleaned_data):
        return self.success_message % cleaned_data


class EditPlayerView(
    LoginRequiredMixin, SuccessMessageExtraTagsMixin, FormViewMixin, IncompleteSelectResponseMixin, generic.UpdateView
):
    login_url = "/login/"
    template_name = "boogie_ui/player_update.html"
    form_class = EditPlayerForm
    success_message = "Profile updated successfully!"
    success_message_extra_tags = "alert-success"

    def get_object(self, **kwargs):
        return self.request.user.player

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["player"] = self.request.user.player
        context["identities"] = self.request.user.player.identities.order_by("created_at")
        return context

    def get_success_url(self):
        return reverse("edit")


class RegisterView(generic.FormView):
    template_name = "boogie_ui/register.html"
    form_class = AccountSetupForm
    success_url = reverse_lazy("edit")

    def post(self, request, *args, **kwargs):
        if not verify_turnstile(request):
            messages.error(
                request,
                "Bot verification failed. Please try again.",
                extra_tags="alert-danger",
            )
            return self.render_to_response(self.get_context_data(form=self.get_form()))
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        form_errors_to_messages(self.request, form)
        return super().form_invalid(form)

    def form_valid(self, form):
        Player.objects.create_full_account(
            username=form.cleaned_data["username"],
            password=form.cleaned_data["password1"],
        )
        user = authenticate(
            self.request,
            username=form.cleaned_data["username"],
            password=form.cleaned_data["password1"],
        )
        login(self.request, user)
        messages.success(
            self.request,
            "Account created successfully. You can now add a GrooveStats API key to submit scores.",
            extra_tags="alert-success",
        )
        return super().form_valid(form)


@require_POST
@login_required(login_url="/login/")
def create_account(request):
    player: Player = request.user.player
    if player.has_full_access:
        messages.error(request, "This account already has a username and password.", extra_tags="alert-danger")
        return redirect("edit")

    form = AccountSetupForm(request.POST, user=request.user)
    if not form.is_valid():
        form_errors_to_messages(request, form)
        return redirect("edit")

    player.enable_password_login(form.cleaned_data["username"], form.cleaned_data["password1"])
    update_session_auth_hash(request, player.user)
    messages.success(
        request,
        "Account created successfully. Your GrooveStats API keys can still submit scores, "
        "but they can no longer be used to log in.",
        extra_tags="alert-success",
    )
    return redirect("edit")


@require_POST
@login_required(login_url="/login/")
def add_identity(request):
    form = AddIdentityForm(request.POST)

    if not form.is_valid():
        form_errors_to_messages(request, form)
        return redirect("edit")

    gs_api_key = form.cleaned_data["gs_api_key"]
    external_id = Player.gs_api_key_to_bs_api_key(gs_api_key)
    myself: Player = request.user.player

    if myself.identities.filter(provider=IdentityProvider.GS_API_KEY, external_id=external_id).exists():
        messages.warning(
            request,
            "This GrooveStats API key is already attached to your profile.",
            extra_tags="alert-warning",
        )
        return redirect("edit")

    try:
        myself.identities.create(provider=IdentityProvider.GS_API_KEY, external_id=external_id)
    except (IntegrityError, ValidationError):
        messages.error(
            request,
            "This GrooveStats API key is already used by another profile.",
            extra_tags="alert-danger",
        )
        return redirect("edit")

    messages.success(request, "GrooveStats API key attached to your profile.", extra_tags="alert-success")
    return redirect("edit")


@require_POST
@login_required(login_url="/login/")
def remove_identity(request, identity_id):
    myself: Player = request.user.player
    identity = get_object_or_404(PlayerIdentity, id=identity_id, player=myself)

    if not myself.has_full_access and myself.identities.count() == 1:
        messages.error(
            request,
            "You can't remove your last GrooveStats API key - add a new one first, otherwise you'd be locked out.",
            extra_tags="alert-danger",
        )
        return redirect("edit")

    identity.delete()
    messages.success(request, "GrooveStats API key removed from your profile.", extra_tags="alert-success")
    return redirect("edit")


class MyProfileView(LoginRequiredMixin, generic.RedirectView):
    login_url = "/login/"

    def get_redirect_url(self, *args, **kwargs):
        player_id = self.request.user.player.id
        return reverse("player", kwargs={"player_id": player_id})


@require_POST
@login_required(login_url="/login/")
def add_rival(request, player_id):
    target_player: Player = Player.get_or_404(id=player_id)
    myself: Player = request.user.player
    myself.rivals.add(player_id)
    myself.save()
    messages.success(
        request,
        f"Added {target_player.name} to your rivals.",
        extra_tags="alert-success",
    )
    return redirect("player", player_id=player_id)


@require_POST
@login_required(login_url="/login/")
def remove_rival(request, player_id):
    target_player: Player = Player.get_or_404(id=player_id)
    myself: Player = request.user.player
    myself.rivals.remove(player_id)
    myself.save()
    messages.success(
        request,
        f"Removed {target_player.name} from your rivals.",
        extra_tags="alert-success",
    )
    return redirect("player", player_id=player_id)


def login_user(request):
    response_status = OK

    if request.POST:
        if not verify_turnstile(request):
            messages.error(
                request,
                "Bot verification failed. Please try again.",
                extra_tags="alert-danger",
            )
            response_status = UNAUTHORIZED
        else:
            user = _authenticate_login(request)
            if user is not None:
                return _login_and_redirect(request, user)
            response_status = UNAUTHORIZED

    next = request.GET.get("next") or request.POST.get("next")
    return render(request, template_name="boogie_ui/login.html", context={"next": next}, status=response_status)


def _authenticate_login(request):
    gs_api_key = request.POST.get("gs_api_key")
    username = request.POST.get("username")
    password = request.POST.get("password")

    if gs_api_key:
        return _authenticate_gs_api_key(request, gs_api_key)
    if username is not None and password is not None:
        return _authenticate_credentials(request, username, password)

    messages.error(request, "Please provide your login credentials.", extra_tags="alert-danger")
    return None


def _authenticate_gs_api_key(request, gs_api_key):
    user = authenticate(request, gs_api_key=gs_api_key)
    if user is not None:
        return user

    player = PlayerIdentity.get_by_gs_api_key(gs_api_key)
    if player and player.has_full_access:
        messages.error(
            request,
            "The provided key belongs to an account that has added a strong authentication method. "
            "The key now only allows you to use the APIs, not to log in.",
            extra_tags="alert-danger",
        )
    else:
        messages.error(
            request,
            "Invalid GS API Key, please try again."
            " This can also mean that you don't have a BoogieStats account yet."
            " Please submit the first score to create an account."
            f""" Consult the <a href="{reverse("manual")}">User Manual</a> for more information.""",
            extra_tags="alert-danger",
        )
    return None


def _authenticate_credentials(request, username, password):
    user = authenticate(request, username=username, password=password)
    if user is not None:
        return user

    messages.error(
        request,
        "Invalid username or password, please try again.",
        extra_tags="alert-danger",
    )
    return None


def _login_and_redirect(request, user):
    login(request, user)
    messages.success(request, "Signed-in successfully.", extra_tags="alert-success")
    next = "/"
    candidate = request.POST.get("next")
    if candidate and url_has_allowed_host_and_scheme(candidate, allowed_hosts=None):
        next = candidate

    return HttpResponseRedirect(next)


def logout_user(request):
    logout(request)
    messages.success(request, "Logged out successfully.", extra_tags="alert-success")
    return redirect(reverse("index"))


class Response404(TemplateResponse):
    status_code = 404


class Handler404(generic.base.TemplateView):
    response_class = Response404
    template_name = "boogie_ui/404.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        fallback_exception = "Page not found."

        context["exception"] = context.get("exception")
        if not isinstance(context["exception"], Managed404Error):
            context["exception"] = fallback_exception

        return context


def user_manual(request):
    port = request.get_port()
    boogiestats_allow_host = request.get_host().removesuffix(f":{port}")  # exclude any ports if present

    # TODO: this uses a WA for reverse proxies that just replaces http with https
    boogiestats_url_prefix = (
        request.build_absolute_uri().replace("http:", "https:").removesuffix(request.get_full_path()) + "/"
    )

    q_and_a = {
        "Will the scores be saved to GrooveStats when I use BoogieStats?": f"""Yes! BoogieStats acts as a proxy for GrooveStats. It records all received scores and also passes them to GrooveStats. You can select which leaderboards you want to see in game in your <a href="{reverse("edit")}">Profile</a>.""",
        "Is it safe?": """It's probably as safe as using a USB Profile on a public machine in an arcade or during a convention. I don't store your GrooveStats API key in a clear form, and the whole key is used only during forwarding scores to GrooveStats. You can inspect the code <a href="https://github.com/florczakraf/boogie-stats" target="_blank">on GitHub</a> or host the app for yourself if you don't plan to use the comparison & leaderboards features.""",
        "What if I play a song that's not in your database?": """BoogieStats will automatically accept and track its scores. It will look like any other ranked song in your game. On the website the song will display a song hash instead of a title until its information is added to the <a href="https://github.com/florczakraf/stepmania-chart-db" target="_blank">public chart database</a>. Please send me a list of packs that are missing when you encounter this issue. Once the song metadata is added to the database, the UI will show it for the scores sent in the past as well.""",
        "Will you support <code>Stats.xml</code> or <code>simply.training</code> jsons?": "Not in the current form. They don't use the unique song identifiers, therefore BoogieStats is not going to try and match songs by their paths, which has already been proven by GrooveStats to be a tedious, troublesome and ambiguous.",
        "Do events held by GrooveStats and the related leaderboards work with BoogieStats?": """ITL and SRPG as well as their custom leaderboards are supported. As for the other events, it's probably a matter of a little time if they introduce a custom API.""",
        "Will it work in a public arcade with a USB Profile?": """Yes, as long as the machine is set up to use BoogieStats. If you run a public machine, please let your players know that their GrooveStats API key would be exposed to a 3rd-party proxy.""",
        "I generated a new API Key, now what?": f"""Don't panic and please don't send any scores before updating your BoogieStats profile. Use your <b>old</b> Api Key to log in to <a href="{reverse("edit")}">Edit Profile</a> page and add the <b>new</b> key in the <code>GrooveStats API Keys</code> section. You can now send scores using the new API Key, and remove the old one once you no longer need it.""",
        "I already sent a score with a new API Key and there are two profiles on the site, now what?": """Currently there's no way to merge profiles, but it's <a href="https://github.com/florczakraf/boogie-stats/issues/84">planned for the future</a>. Please keep your old API Key saved somewhere so that you can claim your profile and scores later in the future.""",
        "How can I support the development of the project?": """If you spot a bug or would like to request a new functionality, please <a href="https://github.com/florczakraf/boogie-stats/issues" target="_blank">create an issue on project's GitHub page.</a> Source code contributions are also welcome, please create an issue before submitting a Pull Request so we can talk about it first.""",
    }

    q_and_a.update(settings.BS_EXTRA_Q_AND_A)

    return render(
        request,
        template_name="boogie_ui/manual.html",
        context={
            "boogiestats_allow_host": boogiestats_allow_host,
            "boogiestats_url_prefix": boogiestats_url_prefix,
            "q_and_a": q_and_a,
        },
    )


class SearchView(LeaderboardSourceMixin, generic.ListView):
    template_name = "boogie_ui/search.html"

    def _process_query(self, user_query):
        query_elements = user_query.split()

        for i, e in enumerate(query_elements):
            if e.startswith("-"):
                continue

            if e.startswith("@"):
                continue

            if e.startswith('"') or e.startswith("'"):
                continue

            query_elements[i] = f"%{e}%"

        return " ".join(query_elements)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        set_sentry_user(self.request)

        r = get_redis()
        if not r:
            return context

        index = r.ft("idx:song")
        user_query = self.request.GET.get("q", "")
        processed_query = self._process_query(user_query)

        q = (
            Query(processed_query)
            .paging((int(self.request.GET.get("page", 1)) - 1) * ENTRIES_PER_PAGE, ENTRIES_PER_PAGE)
            .sort_by("num_plays", asc=False)
        )
        n_results = 0
        results = []
        try:
            redis_search_results = index.search(q)
            n_results = redis_search_results.total
            results = redis_search_results.docs
        except ResponseError as e:
            sentry_sdk.capture_exception(e)
            if "no such index" in str(e):
                message = "BoogieStats instance seems to be misconfigured. Consider letting your admin know about this."
            else:
                message = "Query syntax error. Consider removing/escaping special characters."
            messages.error(
                self.request,
                message,
                extra_tags="alert-danger",
            )

        hashes = []
        for result in results:
            song_hash = result.id.removeprefix("song:")
            hashes.append(song_hash)

        songs = (
            Song.objects.filter(hash__in=hashes)
            .prefetch_related(
                f"{self.lb_source}_highscore",
                f"{self.lb_source}_highscore__player",
            )
            .order_by("-number_of_scores", f"-{self.lb_source}_highscore__{self.lb_source}_score")
        )

        paginator, page, _, is_paginated = self.paginate_queryset(range(n_results), ENTRIES_PER_PAGE)

        context.update(
            {
                "paginator": paginator,
                "page_obj": page,
                "is_paginated": is_paginated,
                "songs": songs,
                "user_query": user_query,
            }
        )

        return context

    def get_queryset(self):
        return None


class PlayerWrappedView(generic.base.TemplateView):
    template_name = "boogie_ui/player_wrapped.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        player_id = self.kwargs["player_id"]
        year = self.kwargs["year"]
        player = Player.get_or_404(id=player_id)
        context["player"] = player
        context["year"] = year
        scores = player.scores.filter(submission_date__year=year)
        context["num_scores"] = scores.count()
        context["num_charts_played"] = scores.values("song").distinct().count()
        set_stars_from_all_scores(context, scores)

        end_of_year = datetime.date(year=year, month=12, day=31)
        start_of_year = datetime.date(year=year, month=1, day=1)

        played_days = (
            player.scores.values("submission_day")
            .filter(submission_day__year=year)
            .annotate(plays=Count("submission_day"))
            .all()
        )
        set_calendar(context, start_of_year, end_of_year, played_days)
        context.update(
            fantastics_plus=0,
            fantastics=0,
            excellents=0,
            greats=0,
            decents=0,
            way_offs=0,
            misses=0,
            steps_hit=0,
            total_steps=0,
        )
        context["wrapped_years"] = range(player.join_date.year, datetime.date.today().year + 1)

        if not context["num_scores"]:
            return context
        most_played_song_data = scores.values("song_id").annotate(plays=Count("song_id")).order_by("-plays").first()
        most_played_song = Song.objects.get(hash=most_played_song_data["song_id"])
        most_played_song_plays = most_played_song_data["plays"]

        previous_day = (played_days[0]["submission_day"] - start_of_year).days
        streak = 1
        longest_streak = 1
        first_day = first_day_candidate = played_days[0]
        for day in played_days:
            day_index = (day["submission_day"] - start_of_year).days

            if previous_day == day_index - 1:
                previous_day = day_index
                streak += 1
                if streak > longest_streak:
                    longest_streak = streak
                    first_day = first_day_candidate
            else:
                previous_day = day_index
                first_day_candidate = day
                streak = 1

        context["played_days"] = len(played_days)
        context["most_plays"] = max(played_days, key=lambda x: x["plays"], default={"plays": 0, "submission_day": "-"})
        context["longest_streak"] = longest_streak
        if first_day is not None:
            context["longest_streak_start"] = first_day["submission_day"]
        context["most_played_song"] = most_played_song
        context["most_played_song_plays"] = most_played_song_plays
        context["highest_itg_score"] = scores.order_by("-itg_score", "submission_date").first()
        context["highest_ex_score"] = scores.order_by("-ex_score", "submission_date").first()

        sums = scores.aggregate(
            fantastics_plus=Sum("fantastics_plus"),
            fantastics=Sum("fantastics"),
            excellents=Sum("excellents"),
            greats=Sum("greats"),
            decents=Sum("decents"),
            way_offs=Sum("way_offs"),
            misses=Sum("misses"),
        )
        context["total_steps"] = sum(sums.values())
        context["steps_hit"] = context["total_steps"] - sums["misses"]

        context.update(sums)

        return context


@require_POST
@login_required(login_url="/login/")
def mark_score_as_gs_submitted(request, pk):
    score: Score = get_object_or_404(Score, pk=pk)
    myself: Player = request.user.player

    if score.player != myself:
        messages.error(request, "You can only modify your own scores!", extra_tags="alert-danger")
        return redirect("score", pk=pk)

    score.gs_status = GSStatus.OK
    score.save()
    messages.success(
        request,
        "Score marked as successfully submitted to GS.",
        extra_tags="alert-success",
    )

    return redirect("score", pk=pk)


class PackView(LeaderboardSourceMixin, generic.TemplateView):
    template_name = "boogie_ui/pack.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        pack_name = self.kwargs["pack_name"]
        pack_charts = get_pack_info(pack_name)

        if not pack_charts:
            raise Managed404Error("Requested pack does not exist.")

        max_num_charts = 1_000
        if len(pack_charts) > max_num_charts:
            context["missing_data"] = len(pack_charts) - max_num_charts

        pack_info = {hash: get_chart_info(hash) for hash in pack_charts[:max_num_charts]}
        songs, used_hashes = self.get_songs_and_hashes(pack_info)

        playcounts = {song.hash: song.number_of_scores for song in Song.objects.filter(hash__in=used_hashes)}

        songs.sort(
            key=lambda diffs: (
                diffs[0]["titletranslit"].lower() or diffs[0]["title"].lower(),
                diffs[0]["artisttranslit"].lower() or diffs[0]["artist"].lower(),
            )
        )

        songs_diffs_split = []
        for diffs in songs:
            diffs_split = defaultdict(list)
            for diff in diffs:
                steps_type_name = STEPS_TYPE_MAPPING.get(diff["steps_type"], diff["steps_type"])
                diff["number_of_scores"] = playcounts.get(diff["hash"], 0)
                diffs_split[steps_type_name].append(diff)
            songs_diffs_split.append(dict(diffs_split))

        display_names = [
            (
                diffs[0]["titletranslit"] or diffs[0]["title"],
                diffs[0]["artisttranslit"] or diffs[0]["artist"],
            )
            for diffs in songs
        ]

        context["pack_name"] = pack_name
        context["songs_diffs_split"] = zip(display_names, songs_diffs_split)

        return context

    def get_songs_and_hashes(self, pack_info):
        used_hashes = set()
        songs = []
        for chart_info in pack_info.values():
            if chart_info["hash"] in used_hashes:
                continue

            used_hashes.add(chart_info["hash"])
            diffs = []
            diffs.append(chart_info)
            for other_diff_hash in chart_info["diffs"]:
                if other_diff_hash in used_hashes:
                    continue
                try:
                    diffs.append(pack_info[other_diff_hash])
                    used_hashes.add(other_diff_hash)
                except KeyError:
                    pass  # the other diff can exist in other pack

            diffs.sort(key=diff_sort_key)
            songs.append(diffs)

        return songs, used_hashes
