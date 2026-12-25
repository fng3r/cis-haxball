import datetime
import math
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
from typing import Iterable

from django import template
from django.contrib.auth.models import User
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    FloatField,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce
from django.db.models.lookups import GreaterThan
from django.utils import timezone

from haxball_site import settings

from ..models import (
    Card,
    CleanSheet,
    Disqualification,
    FreeAgent,
    Goal,
    Group,
    League,
    Match,
    MatchSeries,
    Player,
    PlayerMatchStatistics,
    PlayerTransfer,
    PlayoffBracketSlotStub,
    PlayOffStage,
    Postponement,
    Season,
    Substitution,
    TableMarker,
    Team,
    TeamPenaltyPoints,
    TournamentStage,
    TourNumber,
)

register = template.Library()


@register.filter
def player_match_playtime(match: Match, player: Player):
    if not match or not player or not match.duration:
        return ''

    full_match_time = int(match.duration.total_seconds())
    time_played = 0
    start_players = [*match.team_home_start.all(), *match.team_guest_start.all()]
    if any(start_player.id == player.id for start_player in start_players):
        time_played = full_match_time

    substitutions = getattr(match, 'player_substitutions', None)
    if substitutions is None:
        substitutions = match.match_substitutions.filter(Q(player_in=player) | Q(player_out=player))

    for substitution in substitutions:
        time_until_match_end = full_match_time - int(
            datetime.timedelta(minutes=substitution.time_min, seconds=substitution.time_sec).total_seconds()
        )
        if substitution.player_in_id == player.id:
            time_played += time_until_match_end
        if substitution.player_out_id == player.id:
            time_played -= time_until_match_end

    return datetime.datetime.fromtimestamp(max(0, time_played)).strftime('%M:%S')


@register.filter
def user_in_agents(user):
    return FreeAgent.objects.filter(player=user, is_active=True).exists()


@register.filter
def can_add_entry(user):
    try:
        return timezone.now() - user.user_free_agent.created > timezone.timedelta(hours=6)
    except:
        return True


@register.filter
def date_can(user):
    return user.user_free_agent.created + timezone.timedelta(hours=6)


@register.filter
def current_squad_stats(team):
    return get_team_squad_stats(team, for_current_season=True)


@register.filter
def all_time_squad_stats(team):
    return get_team_squad_stats(team, for_current_season=False)


def get_team_squad_stats(team, for_current_season=False, season=None, tournament_type=None):
    if not season and for_current_season:
        season = Season.objects.filter(is_active=True).first()
    tournament_condition = Q(match__league__type=tournament_type) if tournament_type else Q()
    season_condition = Q(match__league__championship=season) if season else Q()
    stats_condition = tournament_condition & season_condition

    team_players = get_team_squad(team, for_current_season, season)
    players_matches = {pl: get_player_matches(pl, team, season, tournament_type) for pl in team_players}

    goals_subquery = (
        Goal.objects.filter(stats_condition, team=team, author=OuterRef('id'))
        .order_by()
        .values('author')
        .annotate(c=Count('*'))
        .values('c')
    )

    assists_subquery = (
        Goal.objects.filter(stats_condition, team=team, assistent=OuterRef('id'))
        .order_by()
        .values('assistent')
        .annotate(c=Count('*'))
        .values('c')
    )

    subs_out_subquery = (
        Substitution.objects.filter(stats_condition, team=team, player_out=OuterRef('id'))
        .order_by()
        .values('player_out')
        .annotate(c=Count('*'))
        .values('c')
    )

    subs_in_subquery = (
        Substitution.objects.filter(stats_condition, team=team, player_in=OuterRef('id'))
        .order_by()
        .values('player_in')
        .annotate(c=Count('*'))
        .values('c')
    )

    cs_subquery = (
        CleanSheet.objects.filter(stats_condition, team=team, author=OuterRef('id'))
        .order_by()
        .values('author')
        .annotate(c=Count('*'))
        .values('c')
    )

    ogs_subquery = (
        Goal.objects.own_goals()
        .filter(stats_condition, own_goal_team=team, own_goal_author=OuterRef('id'))
        .order_by()
        .values('own_goal_author')
        .annotate(c=Count('*'))
        .values('c')
    )

    yellow_cards_subquery = (
        Card.objects.yellow()
        .filter(stats_condition, team=team, author=OuterRef('id'))
        .order_by()
        .values('author')
        .annotate(c=Count('*'))
        .values('c')
    )

    red_cards_subquery = (
        Card.objects.red()
        .filter(stats_condition, team=team, author=OuterRef('id'))
        .order_by()
        .values('author')
        .annotate(c=Count('*'))
        .values('c')
    )

    players_stats = team_players.annotate(
        goals_c=Coalesce(Subquery(goals_subquery), 0),
        assists_c=Coalesce(Subquery(assists_subquery), 0),
        cs_c=Coalesce(Subquery(cs_subquery), 0),
        ogs_c=Coalesce(Subquery(ogs_subquery), 0),
        subs_out_c=Coalesce(Subquery(subs_out_subquery), 0),
        subs_in_c=Coalesce(Subquery(subs_in_subquery), 0),
        yellow_cards_c=Coalesce(Subquery(yellow_cards_subquery), 0),
        red_cards_c=Coalesce(Subquery(red_cards_subquery), 0),
    ).select_related('name__user_profile', 'player_nation')

    for player in players_stats:
        player.__setattr__('matches_c', players_matches[player])

    if not for_current_season and (season is None or tournament_type is not None):
        players_stats = list(filter(lambda stats: stats.matches_c > 0, players_stats))

    return sorted(players_stats, key=lambda player: player.matches_c, reverse=True)


def get_team_squad(team, current=False, season=None):
    if current:
        return team.players_in_team.all()

    season_condition = Q(season_join=season) if season else ~Q(season_join__in=[])

    return Player.objects.filter(
        Exists(PlayerTransfer.objects.filter(season_condition, to_team=team, trans_player=OuterRef('id')))
    )


def get_player_matches(player, team, season=None, tournament_type=None):
    tournament_condition = Q(league__type=tournament_type) if tournament_type else Q()
    season_condition = Q(league__championship=season) if season else Q()

    return PlayerMatchStatistics.objects.filter(
        tournament_condition,
        season_condition,
        player=player,
        team=team,
        match__is_played=True,
    ).count()


@register.filter
def team_stats_rows_count(stats: defaultdict, season):
    return len(stats[season])


@register.filter
def player_stats_rows_count(stats: defaultdict, season):
    count = 0
    for team in stats[season]:
        count += len(stats[season][team])

    return count


#   Для детальной статы матча
@register.filter
def events_sorted(match: Match):
    cards = match.cards.select_related('team', 'author')
    clean_sheets = match.clean_sheets.select_related('team', 'author')
    substitutions = match.match_substitutions.select_related('team', 'player_in', 'player_out').all()
    all_events = list(
        match.match_goal.select_related('team', 'author', 'assistent', 'own_goal_team', 'own_goal_author').all()
    )
    all_events.extend(cards)
    all_events.extend(clean_sheets)
    for s in substitutions:
        all_events.append(s)

    sorted_events = sorted(all_events, key=lambda event: datetime.time(minute=event.time_min, second=event.time_sec))
    score_home = 0
    score_guest = 0
    for event in sorted_events:
        is_goal = isinstance(event, Goal)
        if is_goal:
            if event.team_id == match.team_home_id:
                score_home += 1
            elif event.team_id == match.team_guest_id:
                score_guest += 1

        event.timeline_score = f'{score_home} : {score_guest}' if is_goal else None

    events_by_time = {'first_time': [], 'second_time': [], 'extra_time': []}
    for event in sorted_events:
        if event.time_min < 8 or event.time_min == 8 and event.time_sec == 0:
            events_by_time['first_time'].append(event)
        elif event.time_min < 16 or event.time_min == 16 and event.time_sec == 0:
            events_by_time['second_time'].append(event)
        else:
            events_by_time['extra_time'].append(event)
    return events_by_time


@register.inclusion_tag('tournament/tournament/partials/playoff_bracket.html')
def playoff_bracket(stage, bracket):
    tours = bracket_tours(stage.tours, bracket)
    slots = get_slots_by_tours(tours)
    return {
        'stage': stage,
        'tours': tours,
        'slots_by_tour': slots,
        'bracket': bracket,
        'bracket_types': PlayOffStage.Bracket,
    }


@register.filter
def group_matches(matches):
    matches_by_group = {}
    for match in matches:
        if match.group not in matches_by_group:
            matches_by_group[match.group] = []
        matches_by_group[match.group].append(match)

    return matches_by_group


@register.simple_tag
def paired_tour_ids(tours):
    tours_by_date = defaultdict(list)
    for tour in tours:
        tours_by_date[tour.date_from].append(tour.id)

    paired_ids = {}
    for same_day_tour_ids in tours_by_date.values():
        if len(same_day_tour_ids) > 1:
            for tour_id in same_day_tour_ids:
                paired_ids[tour_id] = True

    return paired_ids


@register.filter
def bracket_tours(tours, bracket):
    return [tour for tour in tours.all() if tour.bracket == bracket]


@register.filter
def tours_ordered_by_date(tours, bracket):
    return tours.filter(bracket=bracket)


def get_bracket_slots(tours):
    if len(tours) == 0:
        return []

    bracket = tours[0].bracket
    stage = tours[0].stage
    slots = []
    if bracket == PlayOffStage.Bracket.UPPER or stage.has_match_for_third_place:
        slots = [1] + [2 ** (tour.number - 1) for tour in tours][:-1]
    elif bracket == PlayOffStage.Bracket.LOWER:
        slots = [2 ** (tour.number - tour.number // 2 - 1) for tour in tours]
    elif bracket is None:
        slots = [2 ** (tour.number - 1) for tour in tours]

    return slots[::-1]


@dataclass
class BracketSlot:
    number: int
    pair: tuple[Team, Team]
    matches: Iterable[Match]
    stub: PlayoffBracketSlotStub
    label: str | None = None
    series: MatchSeries | None = None

    def is_empty(self):
        return self.pair is None and self.stub is None


def get_slots_by_tours(tours):
    slots_by_tour = {}
    count = 1
    for tour in tours:
        slots = get_tour_slots(tour, tours)
        bracket = tour.bracket
        match bracket:
            case PlayOffStage.Bracket.UPPER:
                bracket_prefix = 'U'
            case PlayOffStage.Bracket.LOWER:
                bracket_prefix = 'L'
            case _:
                bracket_prefix = ''

        for slot in slots:
            if tour.number > 1 or not slot.is_empty():
                slot.label = f'{bracket_prefix}{count}'
                count += 1
        slots_by_tour[tour] = slots

    return slots_by_tour.items()


def _prefetch_tour_series(tour):
    return list(
        tour.series.select_related('team_home', 'team_guest').prefetch_related(
            'tour__stage', Prefetch('matches', queryset=Match.objects.order_by('id'))
        )
    )


def get_tour_slots(tour, tours):
    series_list = _prefetch_tour_series(tour)
    for series in series_list:
        series._prefetched_stage = series.tour.stage
    stubs = list(tour.stubs.all())
    slots_count = get_bracket_slots(tours)[tour.number - 1]
    slots = []
    for slot in range(1, slots_count + 1):
        series = next((s for s in series_list if s.bracket_slot == slot), None)
        pair = (series.team_home, series.team_guest) if series else None
        matches = series.matches.all() if series else None
        stub = get_slot_stub(stubs, slot)
        slots.append(BracketSlot(slot, pair, matches, stub, series=series))

    return slots


@register.filter
def tour_series(tour):
    series_list = _prefetch_tour_series(tour)
    for series in series_list:
        series._prefetched_stage = series.tour.stage
    return series_list


def get_slot_stub(stubs, slot):
    return next((stub for stub in stubs if stub.slot == slot), None)


@register.filter
def has_more_slots_than_next_round(tour, tours):
    slots = get_bracket_slots(tours)
    if tour.number >= len(slots):
        return False

    current_round_slots = slots[tour.number - 1]
    next_round_slots = slots[tour.number]

    return current_round_slots > next_round_slots


@register.filter
def show_connector(tour: TourNumber, tours: Iterable[TourNumber]):
    tours_total = len(tours)
    # since match for third place played in extra tour, ignore that tour
    if tour.stage.has_match_for_third_place:
        tours_total -= 1

    return tour.number < tours_total


@register.filter
def connector_line_height(tour: TourNumber, tours: Iterable[TourNumber]):
    pair_height = 64
    initial_gap = 24

    if tour.number == len(tours) or not has_more_slots_than_next_round(tour, tours):
        return 0

    tour_number = 1
    gap = initial_gap
    slots = get_bracket_slots(tours)
    while tour_number < tour.number:
        current_round_slots = slots[tour_number - 1]
        next_round_slots = slots[tour_number]
        if current_round_slots > next_round_slots:
            gap = pair_height + 2 * gap
        tour_number += 1

    return (pair_height + gap) // 2


def has_match_for_third_place(league):
    return (
        league.type == League.Type.CHAMPIONS_LEAGUE
        and league.championship.number < 12
        or league.type == League.Type.FINALS
    )


@register.filter
def team_score_in_match(team, match):
    if team == match.team_home:
        return match.score_home
    if team == match.team_guest:
        return match.score_guest
    return None


@register.filter
def is_match_winner(team, match):
    return match.is_win(team)


@register.filter
@register.filter
def tour_name(tour: TourNumber):
    if tour.name:
        return tour.name

    return f'{tour.number} тур'


@register.filter
def round_name(tour, tours_total):
    if tour.name:
        return tour.name

    # since match for third place played in extra tour, ignore that tour
    if tour.stage.is_playoff and tour.stage.has_match_for_third_place:
        tours_total -= 1

    if tour.number == tours_total:
        return 'Финал'
    if tour.number == tours_total - 1:
        return '1/2 Финала'
    if tour.number == tours_total - 2:
        return '1/4 Финала'
    if tour.number == tours_total - 3:
        return '1/8 Финала'

    return f'{tour.number} Раунд'


@register.filter
def cup_round_name(tour: TourNumber):
    return round_name(tour, tour.stage.tours.filter(bracket=tour.bracket).count())


@register.filter
def at_index(values, index):
    """values[int(index)] or '' — parallel-list lookup for marker classes per table row."""
    try:
        return values[int(index)]
    except (IndexError, TypeError, ValueError):
        return ''


def get_table_marker_classes(stage: TournamentStage | None, group: Group | None, size: int):
    """Accent-bar CSS classes and tooltip labels per table place (1-based).

    Group-scoped markers take precedence place by place; stage-wide markers fill
    the remaining places. (None, None) (→ legacy promoted/relegated-count
    rendering) is returned only when the stage defines no markers at all.
    """
    if stage is None or size <= 0:
        return None, None
    stage_markers = list(TableMarker.objects.filter(stage=stage, group__isnull=True).order_by('place_from'))
    group_markers = (
        list(TableMarker.objects.filter(stage=stage, group=group).order_by('place_from')) if group is not None else []
    )
    if not stage_markers and not group_markers:
        return None, None
    classes = []
    labels = []
    for place in range(1, size + 1):
        marker = next((m for m in group_markers if m.place_from <= place <= m.place_to), None)
        if marker is None:
            marker = next((m for m in stage_markers if m.place_from <= place <= m.place_to), None)
        classes.append(TABLE_MARKER_CSS_CLASSES.get(marker.color, '') if marker is not None else '')
        labels.append(marker.label or '' if marker is not None else '')
    return classes, labels


TABLE_MARKER_CSS_CLASSES = {
    TableMarker.Color.GREEN.value: 'tw:bg-green-500',
    TableMarker.Color.YELLOW.value: 'tw:bg-yellow-300',
    TableMarker.Color.RED.value: 'tw:bg-red-500',
}


@register.inclusion_tag('tournament/tournament/partials/tournament_table.html', takes_context=True)
def tournament_table(
    context, league: League, stage: TournamentStage, group: Group | None, stage_controlled: bool = False
):
    # Request-scoped cache so that the carried-over stage is computed once
    # no matter how many group tables (general + stage-only) share this page.
    request = context.get('request')
    if request is None:
        carryover_cache = None
    else:
        carryover_cache = getattr(request, '_carryover_table_cache', None)
        if carryover_cache is None:
            carryover_cache = {}
            request._carryover_table_cache = carryover_cache

    table = get_league_table(league, stage, group, carryover_cache=carryover_cache)
    has_penalties = any(x[10] > 0 for x in table)
    awarded_count = group.awarded_count if group is not None else stage.awarded_count
    marker_classes, marker_labels = get_table_marker_classes(stage, group, len(table))

    has_carryover = stage is not None and stage.has_carryover
    stage_only_table = None
    if has_carryover:
        stage_only_table = get_league_table(
            league, stage, group, include_carryover=False, carryover_cache=carryover_cache
        )

    first_half_table = None
    second_half_table = None

    if stage.is_regular and stage.is_round_robin and stage.round_robin_rounds > 1:
        total_tours = stage.tours.count()
        tours_per_round = total_tours // 2
        first_round_end = tours_per_round

        first_half_table = get_league_table(league, stage, group, (1, first_round_end))
        second_half_table = get_league_table(league, stage, group, (first_round_end + 1, total_tours))

    return {
        'table': table,
        'stage': stage,
        'has_penalties': has_penalties,
        'marker_classes': marker_classes,
        'marker_labels': marker_labels,
        'awarded_count': awarded_count,
        'has_carryover': has_carryover,
        'stage_only_table': stage_only_table,
        'first_half_table': first_half_table,
        'second_half_table': second_half_table,
        'stage_controlled': stage_controlled,
    }


@register.simple_tag
def tournament_statistic(league: League):
    """
    Get tournament statistics with support for round-robin stages.
    Returns dict with general_stats, first_round_stats, second_round_stats as arrays.
    """
    # Check if league has single regular stage with round-robin
    stages = league.stages.all()
    show_rounds = False
    first_round_range = None
    second_round_range = None

    if stages.count() == 1:
        stage = stages.first()
        if (
            stage.is_regular
            and hasattr(stage, 'is_round_robin')
            and stage.is_round_robin
            and stage.round_robin_rounds > 1
        ):
            show_rounds = True
            total_tours = stage.tours.count()
            tours_per_round = total_tours // 2
            first_round_range = (1, tours_per_round)
            second_round_range = (tours_per_round + 1, total_tours)

    result = {
        'show_rounds': show_rounds,
        'general_stats': _get_league_statistics(league),
        'stage_stats': [
            {
                'id': str(stage.pk),
                'name': stage.stage_name,
                'stats': _get_league_statistics(league, stage=stage),
            }
            for stage in stages.order_by('order')
        ]
        if stages.count() > 1
        else [],
    }

    if show_rounds:
        result['first_round_stats'] = _get_league_statistics(league, first_round_range)
        result['second_round_stats'] = _get_league_statistics(league, second_round_range)

    return result


def _get_league_statistics(league: League, tour_range: tuple = None, stage: TournamentStage | None = None):
    """Get all statistics for a league, optionally filtered by tour range.
    Returns dict with 'total' and 'avg' arrays."""
    return {
        'total': [
            {
                'title': 'Бомбардиры',
                'players': _get_top_goalscorers(league, tour_range, stage),
                'icon_url': 'img/ico/ball_2.png',
                'icon_title': 'Забито',
            },
            {
                'title': 'Ассистенты',
                'players': _get_top_assistants(league, tour_range, stage),
                'icon_url': 'img/ico/boot_ass_2.png',
                'icon_title': 'Голевые передачи',
                'icon_width': 28,
                'icon_height': 28,
            },
            {
                'title': 'Сухие таймы',
                'players': _get_top_clean_sheets(league, tour_range, stage),
                'icon_url': 'img/ico/clean_sheet1.png',
                'icon_title': 'Сухие таймы',
            },
            {
                'title': 'Результат. действия',
                'players': _get_top_goals_assists(league, tour_range, stage),
                'icon_url': 'img/ico/goal_assist.png',
                'icon_title': 'Голы + передачи',
                'icon_width': 66,
                'icon_height': 28,
            },
            {
                'title': 'Автоголы',
                'players': _get_top_own_goals(league, tour_range, stage),
                'icon_url': 'img/ico/ball_2_og.png',
                'icon_title': 'Автоголы',
            },
            {
                'title': 'Желтые карточки',
                'players': _get_top_yellow_cards(league, tour_range, stage),
                'icon_url': 'img/ico/yellow_card.png',
                'icon_title': 'ЖК',
            },
            {
                'title': 'Красные карточки',
                'players': _get_top_red_cards(league, tour_range, stage),
                'icon_url': 'img/ico/red_card.png',
                'icon_title': 'КК',
            },
        ],
        'avg': [
            {
                'title': 'Бомбардиры',
                'players': _get_top_goalscorers_per_match(league, tour_range, stage),
                'icon_url': 'img/ico/ball_2.png',
                'icon_title': 'Забито',
                'stat_type': 'avg',
            },
            {
                'title': 'Ассистенты',
                'players': _get_top_assistants_per_match(league, tour_range, stage),
                'icon_url': 'img/ico/boot_ass_2.png',
                'icon_title': 'Голевые передачи',
                'icon_width': 28,
                'icon_height': 28,
                'stat_type': 'avg',
            },
            {
                'title': 'Сухие таймы',
                'players': _get_top_clean_sheets_per_match(league, tour_range, stage),
                'icon_url': 'img/ico/clean_sheet1.png',
                'icon_title': 'Сухие таймы',
                'stat_type': 'avg',
            },
            {
                'title': 'Результат. действия',
                'players': _get_top_goals_assists_per_match(league, tour_range, stage),
                'icon_url': 'img/ico/goal_assist.png',
                'icon_title': 'Голы + передачи',
                'icon_width': 66,
                'icon_height': 28,
                'stat_type': 'avg',
            },
            {
                'title': 'Автоголы',
                'players': _get_top_own_goals_per_match(league, tour_range, stage),
                'icon_url': 'img/ico/ball_2_og.png',
                'icon_title': 'Автоголы',
                'stat_type': 'avg',
            },
            {
                'title': 'Желтые карточки',
                'players': _get_top_yellow_cards_per_match(league, tour_range, stage),
                'icon_url': 'img/ico/yellow_card.png',
                'icon_title': 'ЖК',
                'stat_type': 'avg',
            },
            {
                'title': 'Красные карточки',
                'players': _get_top_red_cards_per_match(league, tour_range, stage),
                'icon_url': 'img/ico/red_card.png',
                'icon_title': 'КК',
                'stat_type': 'avg',
            },
        ],
    }


def _get_top_goalscorers(league: League, tour_range: tuple = None, stage=None):
    queryset = Player.objects.select_related('team', 'name__user_profile')
    goals_filter = Q(goals__match__league=league)
    if stage is not None:
        goals_filter &= Q(goals__match__stage=stage)

    if tour_range is not None:
        min_tour, max_tour = tour_range
        goals_filter &= Q(goals__match__numb_tour__number__gte=min_tour, goals__match__numb_tour__number__lte=max_tour)

    return (
        queryset.filter(goals_filter)
        .annotate(
            count=Count('goals'),
            last_team_logo=get_player_last_team_logo_subquery(league),
        )
        .order_by('-count')
    )


def _get_top_goalscorers_per_match(league: League, tour_range: tuple = None, stage=None):
    queryset = Player.objects.select_related('team', 'name__user_profile')
    goals_filter = Q(goals__match__league=league)
    if stage is not None:
        goals_filter &= Q(goals__match__stage=stage)

    if tour_range is not None:
        min_tour, max_tour = tour_range
        goals_filter &= Q(
            goals__match__numb_tour__number__gte=min_tour,
            goals__match__numb_tour__number__lte=max_tour,
        )

    queryset = queryset.filter(goals_filter).annotate(
        goals_count=Count('goals'),
        matches_count=Coalesce(get_player_matches_subquery(league, tour_range, stage), 0),
    )

    queryset = queryset.annotate(
        count=Case(
            When(matches_count__gt=0, then=Cast(F('goals_count'), FloatField()) / F('matches_count')),
            default=Value(0),
            output_field=FloatField(),
        ),
        last_team_logo=get_player_last_team_logo_subquery(league),
    )

    return queryset.filter(matches_count__gte=3, count__gt=0).order_by('-count')


def _get_top_assistants(league: League, tour_range: tuple = None, stage=None):
    queryset = Player.objects.select_related('team', 'name__user_profile')
    assists_filter = Q(assists__match__league=league)
    if stage is not None:
        assists_filter &= Q(assists__match__stage=stage)

    if tour_range is not None:
        min_tour, max_tour = tour_range
        assists_filter &= Q(
            assists__match__numb_tour__number__gte=min_tour, assists__match__numb_tour__number__lte=max_tour
        )

    return (
        queryset.filter(assists_filter)
        .annotate(
            count=Count('assists'),
            last_team_logo=get_player_last_team_logo_subquery(league),
        )
        .order_by('-count')
    )


def _get_top_assistants_per_match(league: League, tour_range: tuple = None, stage=None):
    queryset = Player.objects.select_related('team', 'name__user_profile')
    assists_filter = Q(assists__match__league=league)
    if stage is not None:
        assists_filter &= Q(assists__match__stage=stage)

    if tour_range is not None:
        min_tour, max_tour = tour_range
        assists_filter &= Q(
            assists__match__numb_tour__number__gte=min_tour,
            assists__match__numb_tour__number__lte=max_tour,
        )

    queryset = queryset.filter(assists_filter).annotate(
        assists_count=Count('assists'),
        matches_count=Coalesce(get_player_matches_subquery(league, tour_range, stage), 0),
    )
    queryset = queryset.annotate(
        count=Case(
            When(matches_count__gt=0, then=Cast(F('assists_count'), FloatField()) / F('matches_count')),
            default=Value(0),
            output_field=FloatField(),
        ),
        last_team_logo=get_player_last_team_logo_subquery(league),
    )
    return queryset.filter(matches_count__gte=3, count__gt=0).order_by('-count')


def _get_player_goals_assists_data(league: League, tour_range: tuple = None, stage=None):
    goals_queryset = Goal.objects.regular().filter(match__league=league)
    assists_queryset = Goal.objects.filter(match__league=league, assistent__isnull=False)
    matches_queryset = PlayerMatchStatistics.objects.filter(league=league)

    if stage is not None:
        goals_queryset = goals_queryset.filter(match__stage=stage)
        assists_queryset = assists_queryset.filter(match__stage=stage)
        matches_queryset = matches_queryset.filter(match__stage=stage)

    if tour_range is not None:
        min_tour, max_tour = tour_range
        tour_filter = Q(match__numb_tour__number__gte=min_tour, match__numb_tour__number__lte=max_tour)
        goals_queryset = goals_queryset.filter(tour_filter)
        assists_queryset = assists_queryset.filter(tour_filter)
        matches_queryset = matches_queryset.filter(tour_filter)

    goals_data = goals_queryset.values('author').annotate(goals_count=Count('id'))
    goals_lookup = {data['author']: data['goals_count'] for data in goals_data}

    assists_data = assists_queryset.values('assistent').annotate(assists_count=Count('id'))
    assists_lookup = {data['assistent']: data['assists_count'] for data in assists_data}

    matches_data = matches_queryset.values('player').annotate(matches_count=Count('id', distinct=True))
    matches_lookup = {data['player']: data['matches_count'] for data in matches_data}

    return goals_lookup, assists_lookup, matches_lookup


def _get_top_goals_assists(league: League, tour_range: tuple = None, stage=None):
    goals_lookup, assists_lookup, matches_lookup = _get_player_goals_assists_data(league, tour_range, stage)

    players = (
        Player.objects.select_related('team', 'name__user_profile')
        .filter(id__in=matches_lookup.keys())
        .annotate(last_team_logo=get_player_last_team_logo_subquery(league))
    )

    result = []
    for player in players:
        goals_count = goals_lookup.get(player.id, 0)
        assists_count = assists_lookup.get(player.id, 0)
        matches_count = matches_lookup.get(player.id, 0)
        total_count = goals_count + assists_count

        if total_count > 0 and matches_count > 0:
            player.goals_count = goals_count
            player.assists_count = assists_count
            player.matches_count = matches_count
            player.count = total_count
            result.append(player)

    return sorted(result, key=lambda x: x.count, reverse=True)


def _get_top_goals_assists_per_match(league: League, tour_range: tuple = None, stage=None):
    goals_lookup, assists_lookup, matches_lookup = _get_player_goals_assists_data(league, tour_range, stage)

    players = (
        Player.objects.select_related('team', 'name__user_profile')
        .filter(id__in=matches_lookup.keys())
        .annotate(last_team_logo=get_player_last_team_logo_subquery(league))
    )

    result = []
    for player in players:
        goals_count = goals_lookup.get(player.id, 0)
        assists_count = assists_lookup.get(player.id, 0)
        matches_count = matches_lookup.get(player.id, 0)

        if matches_count >= 3:
            total_count = goals_count + assists_count
            if total_count > 0:
                player.goals_count = goals_count
                player.assists_count = assists_count
                player.matches_count = matches_count
                player.count = float(total_count) / matches_count
                result.append(player)

    return sorted(result, key=lambda x: x.count, reverse=True)


def _get_top_clean_sheets(league: League, tour_range: tuple = None, stage=None):
    return _get_top_players_by_event(league, 'clean_sheets', tour_range=tour_range, stage=stage)


def _get_top_clean_sheets_per_match(league: League, tour_range: tuple = None, stage=None):
    return _get_top_players_by_event_per_match(league, 'clean_sheets', tour_range=tour_range, stage=stage)


def _get_top_own_goals(league: League, tour_range: tuple = None, stage=None):
    own_goals_filter = Q(own_goals__match__league=league)
    if stage is not None:
        own_goals_filter &= Q(own_goals__match__stage=stage)
    if tour_range is not None:
        min_tour, max_tour = tour_range
        own_goals_filter &= Q(
            own_goals__match__numb_tour__number__gte=min_tour,
            own_goals__match__numb_tour__number__lte=max_tour,
        )
    return (
        Player.objects.select_related('team', 'name__user_profile')
        .filter(own_goals_filter)
        .annotate(count=Count('own_goals'), last_team_logo=get_player_last_team_logo_subquery(league))
        .order_by('-count')
    )


def _get_top_own_goals_per_match(league: League, tour_range: tuple = None, stage=None):
    own_goals = Goal.objects.own_goals().filter(match__league=league, own_goal_author=OuterRef('id'))
    if stage is not None:
        own_goals = own_goals.filter(match__stage=stage)
    if tour_range is not None:
        min_tour, max_tour = tour_range
        own_goals = own_goals.filter(
            match__numb_tour__number__gte=min_tour,
            match__numb_tour__number__lte=max_tour,
        )
    own_goals_count = Subquery(own_goals.order_by().values('own_goal_author').annotate(c=Count('id')).values('c'))
    return (
        Player.objects.select_related('team', 'name__user_profile')
        .annotate(
            own_goals_count=Coalesce(own_goals_count, 0),
            matches_count=Coalesce(get_player_matches_subquery(league, tour_range, stage), 0),
            last_team_logo=get_player_last_team_logo_subquery(league),
        )
        .filter(matches_count__gte=3, own_goals_count__gt=0)
        .annotate(count=Cast(F('own_goals_count'), FloatField()) / F('matches_count'))
        .order_by('-count')
    )


def _get_top_yellow_cards(league: League, tour_range: tuple = None, stage=None):
    return _get_top_players_by_event(league, 'cards', Card.Kind.YELLOW, tour_range, stage)


def _get_top_yellow_cards_per_match(league: League, tour_range: tuple = None, stage=None):
    return _get_top_players_by_event_per_match(league, 'cards', Card.Kind.YELLOW, tour_range, stage)


def _get_top_red_cards(league: League, tour_range: tuple = None, stage=None):
    return _get_top_players_by_event(league, 'cards', Card.Kind.RED, tour_range, stage)


def _get_top_red_cards_per_match(league: League, tour_range: tuple = None, stage=None):
    return _get_top_players_by_event_per_match(league, 'cards', Card.Kind.RED, tour_range, stage)


def _get_top_players_by_event(
    league: League,
    relation: str,
    kind: str | None = None,
    tour_range: tuple | None = None,
    stage=None,
):
    queryset = Player.objects.select_related('team', 'name__user_profile')
    event_filter = Q(**{f'{relation}__match__league': league})
    if kind is not None:
        event_filter &= Q(**{f'{relation}__kind': kind})
    if stage is not None:
        event_filter &= Q(**{f'{relation}__match__stage': stage})

    if tour_range is not None:
        min_tour, max_tour = tour_range
        event_filter &= Q(
            **{
                f'{relation}__match__numb_tour__number__gte': min_tour,
                f'{relation}__match__numb_tour__number__lte': max_tour,
            }
        )

    return (
        queryset.filter(event_filter)
        .annotate(
            count=Count(f'{relation}__match__league'),
            last_team_logo=get_player_last_team_logo_subquery(league),
        )
        .order_by('-count')
    )


def _get_top_players_by_event_per_match(
    league: League,
    relation: str,
    kind: str | None = None,
    tour_range: tuple | None = None,
    stage=None,
):
    queryset = Player.objects.select_related('team', 'name__user_profile')
    event_filter = Q(**{f'{relation}__match__league': league})
    if kind is not None:
        event_filter &= Q(**{f'{relation}__kind': kind})
    if stage is not None:
        event_filter &= Q(**{f'{relation}__match__stage': stage})

    if tour_range is not None:
        min_tour, max_tour = tour_range
        event_filter &= Q(
            **{
                f'{relation}__match__numb_tour__number__gte': min_tour,
                f'{relation}__match__numb_tour__number__lte': max_tour,
            }
        )

    queryset = queryset.filter(event_filter).annotate(
        events_count=Count(f'{relation}__match__league'),
        matches_count=Coalesce(get_player_matches_subquery(league, tour_range, stage), 0),
    )
    queryset = queryset.annotate(
        count=Case(
            When(matches_count__gt=0, then=Cast(F('events_count'), FloatField()) / F('matches_count')),
            default=Value(0),
            output_field=FloatField(),
        ),
        last_team_logo=get_player_last_team_logo_subquery(league),
    )
    return queryset.filter(matches_count__gte=3, count__gt=0).order_by('-count')


def get_player_last_team_logo_subquery(league: League):
    return Subquery(
        PlayerTransfer.objects.filter(
            trans_player=OuterRef('id'),
            season_join=league.championship,
            to_team__leagues=league,
        )
        .values('to_team__logo')
        .order_by('-date_join')[:1]
    )


def get_player_matches_subquery(league: League, tour_range: tuple = None, stage=None):
    queryset = PlayerMatchStatistics.objects.filter(player=OuterRef('id'), league=league)

    if stage is not None:
        queryset = queryset.filter(match__stage=stage)

    if tour_range is not None:
        min_tour, max_tour = tour_range
        queryset = queryset.filter(match__numb_tour__number__gte=min_tour, match__numb_tour__number__lte=max_tour)

    return Subquery(queryset.order_by().values('player').annotate(c=Count('id', distinct=True)).values('c'))


def get_player_goals_subquery(league: League):
    return Subquery(
        Goal.objects.filter(author=OuterRef('id'), match__league=league)
        .order_by()
        .values('author')
        .annotate(c=Count('id', distinct=True))
        .values('c')
    )


def get_player_assists_subquery(league: League):
    return Subquery(
        Goal.objects.filter(assistent=OuterRef('id'), match__league=league)
        .order_by()
        .values('assistent')
        .annotate(c=Count('id', distinct=True))
        .values('c')
    )


@register.simple_tag
def team_seasons(team):
    return (
        Season.objects.filter(tournaments_in_season__teams=team)
        .distinct()
        .prefetch_related(
            Prefetch(
                'tournaments_in_season',
                queryset=League.objects.filter(teams=team)
                .prefetch_related(
                    Prefetch(
                        'stages',
                        queryset=TournamentStage.objects.filter(teams=team)
                        .distinct()
                        .prefetch_related(
                            'tours__league',
                            Prefetch(
                                'matches',
                                queryset=Match.objects.filter(Q(team_home=team) | Q(team_guest=team))
                                .select_related(
                                    'team_home',
                                    'team_guest',
                                    'numb_tour__league',
                                    'series__team_home',
                                    'series__team_guest',
                                )
                                .prefetch_related(
                                    'numb_tour__stage',
                                    'series__tour__stage',
                                    Prefetch('series__matches', queryset=Match.objects.order_by('id')),
                                )
                                .order_by('numb_tour__date_from', 'numb_tour__number', 'id'),
                                to_attr='team_matches',
                            ),
                        )
                        .order_by('order'),
                    ),
                )
                .annotate(has_multiple_stages=GreaterThan(Coalesce(Count('stages'), 0), 1))
                .order_by('priority', 'id'),
                to_attr='team_leagues',
            ),
        )
        .order_by('-number')
    )


@register.filter
def group_by_series(matches):
    """Group matches into multi-match MatchSeries and standalone singles.

    Expects matches to have series prefetched (select_related('series',
    ...) plus 'series__matches' for match counting). Returns a list of
    {'series': ..., 'matches': [...]} dicts for series with more than one
    match and {'match': ...} dicts for everything else.
    """
    groups = []
    current_series = None
    current_matches = []

    def flush():
        nonlocal current_series, current_matches
        if current_series is None:
            return
        series_matches = current_series.matches.all()
        if len(series_matches) > 1:
            groups.append({'series': current_series, 'matches': current_matches})
        else:
            groups.extend({'match': match} for match in current_matches)
        current_series = None
        current_matches = []

    for match in matches:
        series = match.series
        if current_series is not None and series == current_series:
            current_matches.append(match)
        elif series is not None:
            flush()
            current_series = series
            if not hasattr(series, '_prefetched_stage'):
                series._prefetched_stage = series.tour.stage
            current_matches = [match]
        else:
            flush()
            groups.append({'match': match})

    flush()
    return groups


@register.simple_tag
def player_seasons(player):
    goals_subquery = (
        Goal.objects.filter(author=player, match=OuterRef('id'))
        .order_by()
        .values('match')
        .annotate(c=Count('*'))
        .values('c')
    )
    assists_subquery = (
        Goal.objects.filter(assistent=player, match=OuterRef('id'))
        .order_by()
        .values('match')
        .annotate(c=Count('*'))
        .values('c')
    )
    cs_subquery = (
        CleanSheet.objects.filter(author=player, match=OuterRef('id'))
        .order_by()
        .values('match')
        .annotate(c=Count('*'))
        .values('c')
    )
    ogs_subquery = (
        Goal.objects.own_goals()
        .filter(own_goal_author=player, match=OuterRef('id'))
        .order_by()
        .values('match')
        .annotate(c=Count('*'))
        .values('c')
    )
    return (
        Season.objects.filter(
            Exists(PlayerMatchStatistics.objects.filter(player=player, league__championship=OuterRef('id')))
        )
        .prefetch_related(
            Prefetch(
                'tournaments_in_season',
                queryset=League.objects.filter(
                    Exists(PlayerMatchStatistics.objects.filter(player=player, league=OuterRef('id')))
                )
                .prefetch_related(
                    Prefetch(
                        'stages',
                        queryset=TournamentStage.objects.filter(
                            Exists(PlayerMatchStatistics.objects.filter(player=player, match__stage=OuterRef('id')))
                        )
                        .distinct()
                        .prefetch_related(
                            'tours__league',
                            Prefetch(
                                'matches',
                                queryset=Match.objects.filter(
                                    Exists(PlayerMatchStatistics.objects.filter(player=player, match=OuterRef('id'))),
                                    is_played=True,
                                )
                                .select_related('team_home', 'team_guest', 'numb_tour__league')
                                .select_related('series__team_home', 'series__team_guest')
                                .prefetch_related(
                                    'numb_tour__stage',
                                    'series__tour__stage',
                                    Prefetch('series__matches', queryset=Match.objects.order_by('id')),
                                    'team_home_start',
                                    'team_guest_start',
                                    Prefetch(
                                        'match_substitutions',
                                        queryset=Substitution.objects.filter(
                                            Q(player_in=player) | Q(player_out=player)
                                        ),
                                        to_attr='player_substitutions',
                                    ),
                                )
                                .annotate(
                                    player_team_id=Subquery(
                                        PlayerMatchStatistics.objects.filter(
                                            player=player,
                                            match=OuterRef('id'),
                                        ).values('team')[:1]
                                    ),
                                    player_goals=Coalesce(Subquery(goals_subquery, output_field=IntegerField()), 0),
                                    player_assists=Coalesce(Subquery(assists_subquery, output_field=IntegerField()), 0),
                                    player_cs=Coalesce(Subquery(cs_subquery, output_field=IntegerField()), 0),
                                    player_ogs=Coalesce(Subquery(ogs_subquery, output_field=IntegerField()), 0),
                                )
                                .order_by('numb_tour__date_from', 'numb_tour__number', 'id'),
                                to_attr='player_matches',
                            ),
                        )
                        .order_by('order'),
                    ),
                )
                .annotate(has_multiple_stages=GreaterThan(Coalesce(Count('stages'), 0), 1))
                .order_by('priority', 'id'),
                to_attr='player_leagues',
            ),
        )
        .order_by('-number')
    )


@register.simple_tag
def player_transfers_by_season(player):
    transfers = (
        PlayerTransfer.objects.filter(trans_player=player, is_technical=False)
        .select_related('from_team', 'to_team', 'season_join', 'trans_player__name__user_profile')
        .order_by('-date_join')
    )
    return {season: list(transfers) for season, transfers in groupby(transfers, lambda x: x.season_join)}


def sort_teams(league: League):
    lt = get_league_table(league)
    return [i[0] for i in lt]


def _apply_carryover_mode(source_points: int, source_exact: float, mode: str) -> tuple[int, float, bool]:
    """Convert source-stage total into (bonus_display, bonus_exact, was_rounded)."""
    if mode == TournamentStage.CarryoverMode.FULL:
        return source_points, source_exact, source_points != source_exact
    if mode == TournamentStage.CarryoverMode.HALF_UP:
        bonus_display = math.ceil(source_points / 2)
        return bonus_display, source_points / 2, bonus_display != source_points / 2
    if mode == TournamentStage.CarryoverMode.HALF_DOWN:
        bonus_display = math.floor(source_points / 2)
        return bonus_display, source_points / 2, bonus_display != source_points / 2
    return 0, 0.0, False


def _get_stage_direct_stats(
    league: League,
    source: TournamentStage,
    teams: list,
    prefetched_matches: Iterable[Match] | None = None,
    cache: dict | None = None,
) -> dict[int, dict]:
    """W/D/L and goals earned in `source` stage (all groups), without penalties or bonuses.

    DB path fetches all of the stage's matches in one query and aggregates in Python;
    the result is shared through `cache` (request-scoped) so that every group table
    on the page reuses it instead of recomputing.
    """
    cache_key = ('direct_stats', league.pk, source.pk)
    if cache is not None and prefetched_matches is None and cache_key in cache:
        full_stats = cache[cache_key]
        return {team.id: dict(full_stats.get(team.id, _empty_stats())) for team in teams}

    if prefetched_matches is None:
        matches = list(
            Match.objects.filter(league=league, stage=source, is_played=True).select_related(
                'team_home', 'team_guest', 'result__winner'
            )
        )
        aggregate_for = None
    else:
        matches = prefetched_matches
        aggregate_for = {team.id for team in teams}

    by_id: dict[int, dict] = {}

    def stats_for(team_id: int) -> dict:
        return by_id.setdefault(team_id, _empty_stats())

    for match in matches:
        if not match.is_played or match.stage_id != source.pk:
            continue
        home_id, guest_id = match.team_home_id, match.team_guest_id
        if aggregate_for is not None and home_id not in aggregate_for and guest_id not in aggregate_for:
            continue
        home = match.team_home
        guest = match.team_guest
        for team_id, team in ((home_id, home), (guest_id, guest)):
            if aggregate_for is not None and team_id not in aggregate_for:
                continue
            entry = stats_for(team_id)
            entry['played'] += 1
            entry['scored'] += match.scored_by(team)
            entry['conceded'] += match.conceded_by(team)
            if match.is_win(team):
                entry['wins'] += 1
            elif match.is_draw():
                entry['draws'] += 1
            else:
                entry['losses'] += 1

    if cache is not None and prefetched_matches is None:
        cache[cache_key] = {team_id: dict(entry) for team_id, entry in by_id.items()}
    return {team.id: by_id.get(team.id, _empty_stats()) for team in teams}


def _empty_stats() -> dict:
    return {'played': 0, 'wins': 0, 'draws': 0, 'losses': 0, 'scored': 0, 'conceded': 0}


def _get_stage_penalties(source: TournamentStage, teams: list, cache: dict | None = None) -> dict[int, int]:
    cache_key = ('penalties', source.pk)
    if cache is not None and cache_key in cache:
        full_penalties = cache[cache_key]
        return {team.id: full_penalties.get(team.id, 0) for team in teams}
    penalties_by_team = {
        entry['team']: entry['penalty']
        for entry in (
            TeamPenaltyPoints.objects.filter(stage=source, team__in=teams)
            .annotate(penalty=Sum('penalty_points'))
            .values('team', 'penalty')
        )
    }
    if cache is not None:
        cache[cache_key] = dict(penalties_by_team)
    return penalties_by_team


def _get_stage_accumulated_stats(
    league: League,
    stage: TournamentStage,
    teams: list,
    prefetched_matches: Iterable[Match] | None = None,
    _depth: int = 0,
    cache: dict | None = None,
) -> dict[int, dict]:
    """Stats accumulated up to and including `stage` (transitive through FULL_STATS carryovers)."""
    accumulated = _get_stage_direct_stats(league, stage, teams, prefetched_matches, cache)
    if stage is None or _depth > 5:
        return accumulated
    if not stage.has_carryover:
        return accumulated
    if stage.carryover_scope != TournamentStage.CarryoverScope.FULL_STATS:
        return accumulated
    source = stage.carryover_from
    if source is None:
        return accumulated
    if isinstance(source, int):
        source = TournamentStage.objects.filter(pk=source).first()
        if source is None:
            return accumulated
    parent = _get_stage_accumulated_stats(league, source, teams, prefetched_matches, _depth + 1, cache)
    for team in teams:
        inherited = parent.get(team.id)
        if inherited is None:
            continue
        own = accumulated[team.id]
        for key in ('played', 'wins', 'draws', 'losses', 'scored', 'conceded'):
            own[key] += inherited[key]
    return accumulated


def _get_stage_base_points(
    league: League,
    source: TournamentStage,
    teams: list,
    prefetched_matches: Iterable[Match] | None = None,
    cache: dict | None = None,
) -> dict[int, int]:
    """Points earned in `source` stage (all groups), including that stage's penalties, excluding its own bonus."""
    penalties_by_team = _get_stage_penalties(source, teams, cache)
    direct_stats = _get_stage_direct_stats(league, source, teams, prefetched_matches, cache)
    return {
        team.id: direct_stats[team.id]['wins'] * 3 + direct_stats[team.id]['draws'] - penalties_by_team.get(team.id, 0)
        for team in teams
    }


def _get_carryover_bonus(
    league: League,
    stage: TournamentStage | None,
    teams: list,
    prefetched_matches: Iterable[Match] | None = None,
    _depth: int = 0,
    cache: dict | None = None,
) -> dict[int, tuple[int, float, bool]]:
    """Bonus points each team carries into `stage` from `stage.carryover_from`.

    Returns {team_id: (bonus_display, bonus_exact, was_rounded)}. bonus_exact keeps
    the unrounded value so that e.g. Belgium's halved-points tie-breaker
    (larger pre-rounding total ranks higher) works as a secondary sort key.
    """
    if stage is None or _depth > 5:
        return {}
    if not stage.has_carryover:
        return {}
    source = stage.carryover_from
    if source is None:
        return {}
    if isinstance(source, int):
        source = TournamentStage.objects.filter(pk=source).first()
        if source is None:
            return {}
    mode = stage.carryover_mode
    if mode == TournamentStage.CarryoverMode.NONE:
        return {}

    base_points = _get_stage_base_points(league, source, teams, prefetched_matches, cache)
    parent_bonus = _get_carryover_bonus(league, source, teams, prefetched_matches, _depth + 1, cache)

    result = {}
    for team in teams:
        parent_display, parent_exact, _ = parent_bonus.get(team.id, (0, 0.0, False))
        source_total = base_points.get(team.id, 0) + parent_display
        source_exact = float(base_points.get(team.id, 0)) + parent_exact
        result[team.id] = _apply_carryover_mode(source_total, source_exact, mode)
    return result


def get_league_table(
    league: League,
    stage: TournamentStage = None,
    group: Group = None,
    tour_range: tuple = None,
    prefetched_matches: Iterable[Match] | None = None,
    include_carryover: bool = True,
    carryover_cache: dict | None = None,
):
    always_true = ~Q(pk__in=[])
    stage_condition = Q(stages=stage) if stage is not None else always_true
    group_condition = Q(groups=group) if group is not None else always_true
    teams = list(Team.objects.filter(stage_condition, group_condition, leagues=league))
    teams_count = len(teams)
    penalties_by_team = {
        entry['team']: entry['penalty']
        for entry in (
            TeamPenaltyPoints.objects.filter(stage=stage, team__in=teams)
            .annotate(penalty=Sum('penalty_points'))
            .values('team', 'penalty')
        )
    }

    points = [0 for _ in range(teams_count)]  # Количество очков
    penalties = [0 for _ in range(teams_count)]  # Количество очков
    goal_diff = [0 for _ in range(teams_count)]  # Разница мячей
    scored = [0 for _ in range(teams_count)]  # Мячей забито
    conceded = [0 for _ in range(teams_count)]  # Мячей пропущено
    matches_played = [0 for _ in range(teams_count)]  # Игр сыграно
    wins = [0 for _ in range(teams_count)]  # Побед
    draws = [0 for _ in range(teams_count)]  # Ничей
    losses = [0 for _ in range(teams_count)]  # Поражений
    last_matches = [[] for _ in range(teams_count)]
    teams_indexes = {}
    opponents_by_team = defaultdict(list)

    for i, team in enumerate(teams):
        teams_indexes[team] = i
        if prefetched_matches is None:
            matches = Match.objects.select_related('team_home', 'team_guest', 'result__winner', 'numb_tour').filter(
                Q(team_home=team) | Q(team_guest=team),
                league=league,
                stage=stage,
                group=group,
                is_played=True,
            )
        else:
            matches = [
                match
                for match in prefetched_matches
                if match.is_played
                and team.id in (match.team_home_id, match.team_guest_id)
                and match.stage_id == getattr(stage, 'id', None)
                and match.group_id == getattr(group, 'id', None)
            ]
        if tour_range is not None:
            min_tour, max_tour = tour_range
            if prefetched_matches is None:
                matches = matches.filter(numb_tour__number__gte=min_tour, numb_tour__number__lte=max_tour)
            else:
                matches = [match for match in matches if min_tour <= match.numb_tour.number <= max_tour]
        matches_played[i] = matches.count() if prefetched_matches is None else len(matches)
        penalty_points = penalties_by_team.get(team.id, 0)

        wins_count = 0
        draws_count = 0
        losses_count = 0
        goals_scored = 0
        goals_conceded = 0
        for match in matches:
            goals_scored += match.scored_by(team)
            goals_conceded += match.conceded_by(team)

            if match.is_win(team):
                wins_count += 1
                last_matches[i].append((match, 1))
            elif match.is_draw():
                draws_count += 1
                last_matches[i].append((match, 0))
            else:
                losses_count += 1
                last_matches[i].append((match, -1))

            if team == match.team_home:
                opponents_by_team[team].append(match.team_guest)
            elif team == match.team_guest:
                opponents_by_team[team].append(match.team_home)

        last_matches[i] = sorted(last_matches[i], key=lambda x: x[0].numb_tour.number)[-5:]
        points[i] = wins_count * 3 + draws_count * 1 - penalty_points
        penalties[i] = penalty_points
        goal_diff[i] = goals_scored - goals_conceded
        scored[i] = goals_scored
        conceded[i] = goals_conceded
        wins[i] = wins_count
        losses[i] = losses_count
        draws[i] = draws_count

    # Points carried over from a previous stage (league-split format, e.g. Belgium/Austria).
    # POINTS_ONLY scope: matches, wins and goals are computed from this stage's matches.
    # FULL_STATS scope: И/В/Н/П/ЗМ/ПМ accumulate from the previous stage(s), only points are rebased.
    # Applied to full-stage tables only, not to tour_range slices (1st/2nd half tabs).
    # Form (last 5) always reflects this stage's matches.
    carry_bonus = [0 for _ in range(teams_count)]
    carry_rounded = [False for _ in range(teams_count)]
    points_exact = [float(value) for value in points]
    if tour_range is None and include_carryover:
        carryover = _get_carryover_bonus(league, stage, teams, prefetched_matches, cache=carryover_cache)
        for i, team in enumerate(teams):
            bonus = carryover.get(team.id)
            if bonus is None:
                continue
            bonus_display, bonus_exact, was_rounded = bonus
            carry_bonus[i] = bonus_display
            carry_rounded[i] = was_rounded
            points[i] += bonus_display
            points_exact[i] += bonus_exact
        if stage is not None and carryover and stage.carryover_scope == TournamentStage.CarryoverScope.FULL_STATS:
            source = stage.carryover_from
            if isinstance(source, int):
                source = TournamentStage.objects.filter(pk=source).first()
            if source is not None:
                inherited = _get_stage_accumulated_stats(
                    league, source, teams, prefetched_matches, cache=carryover_cache
                )
                for i, team in enumerate(teams):
                    base = inherited.get(team.id)
                    if base is None:
                        continue
                    matches_played[i] += base['played']
                    wins[i] += base['wins']
                    draws[i] += base['draws']
                    losses[i] += base['losses']
                    scored[i] += base['scored']
                    conceded[i] += base['conceded']
                    goal_diff[i] = scored[i] - conceded[i]

    if stage is not None and stage.use_buchholz:
        buccholz = [0 for _ in range(teams_count)]
        for i, team in enumerate(teams):
            for opponent in opponents_by_team[team]:
                opponent_index = teams_indexes[opponent]
                buccholz[i] += points[opponent_index]

        table = zip(
            teams,
            matches_played,
            wins,
            draws,
            losses,
            scored,
            conceded,
            goal_diff,
            points,
            last_matches,
            penalties,
            buccholz,
        )
        return sorted(table, key=lambda x: (x[8], x[11], x[7], x[5]), reverse=True)

    table = zip(
        teams,
        matches_played,
        wins,
        draws,
        losses,
        scored,
        conceded,
        goal_diff,
        points,
        last_matches,
        penalties,
        carry_bonus,
        carry_rounded,
    )
    exact_by_team_id = {team.id: exact for team, exact in zip(teams, points_exact)}
    sorted_table = sorted(table, key=lambda x: (x[8], exact_by_team_id[x[0].id], x[7], x[5]), reverse=True)
    result = []
    i = 0
    while i < len(sorted_table) - 1:
        mini_table = [sorted_table[i][0]]
        mini_res = [sorted_table[i]]
        k = i
        for j in range(i + 1, len(sorted_table)):
            if (
                sorted_table[i][8] == sorted_table[j][8]
                and exact_by_team_id[sorted_table[i][0].id] == exact_by_team_id[sorted_table[j][0].id]
            ):
                mini_table.append(sorted_table[j][0])
                mini_res.append(sorted_table[j])
                k += 1
            else:
                k += 1
                break
        if len(mini_table) >= 2:
            teams_count = len(mini_table)
            points = [0 for _ in range(teams_count)]  # Количество очков
            goal_diff = [0 for _ in range(teams_count)]  # Разница мячей
            scored = [0 for _ in range(teams_count)]  # Мячей забито
            conceded = [0 for _ in range(teams_count)]  # Мячей пропущено
            matches_played = [0 for _ in range(teams_count)]  # Игр сыграно
            wins = [0 for _ in range(teams_count)]  # Побед
            draws = [0 for _ in range(teams_count)]  # Ничей
            losses = [0 for _ in range(teams_count)]  # Поражений
            for i, team in enumerate(mini_table):
                matches = []
                if prefetched_matches is None:
                    matches_all = Match.objects.select_related(
                        'team_home', 'team_guest', 'result__winner', 'numb_tour'
                    ).filter(
                        Q(team_home=team) | Q(team_guest=team),
                        league=league,
                        is_played=True,
                    )
                else:
                    matches_all = [
                        match
                        for match in prefetched_matches
                        if match.is_played and team.id in (match.team_home_id, match.team_guest_id)
                    ]
                for match in matches_all:
                    if (match.team_home in mini_table) and (match.team_guest in mini_table):
                        matches.append(match)
                matches_played[i] = len(matches)

                wins_count = 0
                draws_count = 0
                losses_count = 0
                goals_scored = 0
                goals_conceded = 0
                for match in matches:
                    goals_scored += match.scored_by(team)
                    goals_conceded += match.conceded_by(team)

                    if match.is_win(team):
                        wins_count += 1
                    elif match.is_draw():
                        draws_count += 1
                    else:
                        losses_count += 1
                points[i] = wins_count * 3 + draws_count * 1
                goal_diff[i] = goals_scored - goals_conceded
                scored[i] = goals_scored
                conceded[i] = goals_conceded
                wins[i] = wins_count
                losses[i] = losses_count
                draws[i] = draws_count
            table = zip(mini_table, matches_played, wins, draws, losses, scored, conceded, goal_diff, points)
            lss = sorted(table, key=lambda x: (x[8], x[7], x[5]), reverse=True)
            for lll in lss:
                for h in mini_res:
                    if lll[0] == h[0]:
                        result.append(h)
                        break
        else:
            result.append(mini_res[0])
        i = k

    if len(result) < len(sorted_table):
        result.append(sorted_table[len(sorted_table) - 1])

    return result


@register.filter
def current_league(team):
    primary_league = League.objects.filter(
        teams=team,
        type__in=[League.Type.PREMIER_LEAGUE, League.Type.FIRST_LEAGUE, League.Type.SECOND_LEAGUE],
        championship__is_active=True,
    ).first()

    if primary_league is not None:
        return primary_league

    return League.objects.filter(teams=team, championship__is_active=True).first()


@register.filter
def current_position(team):
    league = current_league(team)
    if not league:
        return '-'

    teams = list(league.teams.all())
    if team not in teams:
        return '-'

    sorted_teams = list(sort_teams(league))
    return sorted_teams.index(team) + 1


@register.inclusion_tag('core/include/teams_in_navbar.html')
def teams_in_navbar():
    leagues = (
        League.objects.filter(
            type__in=[
                League.Type.PREMIER_LEAGUE,
                League.Type.FIRST_LEAGUE,
                League.Type.SECOND_LEAGUE,
                League.Type.CHAMPIONS_LEAGUE,
                League.Type.FINALS,
            ],
            championship__is_active=True,
        )
        .prefetch_related(Prefetch('teams', queryset=Team.objects.order_by('title')))
        .annotate(teams_count=Count('teams'))
        .filter(teams_count__gt=0)
        .order_by('priority')
    )

    if leagues:
        return {'leagues': leagues}

    all_teams = Team.objects.filter(leagues__championship__is_active=True)
    if not all_teams.exists():
        all_teams = Team.objects.annotate(players_count=Count('players_in_team')).filter(players_count__gt=0)
    all_teams = all_teams.order_by('title')

    return {'leagues': leagues, 'all_teams': all_teams}


@register.filter
def event_time(event):
    return datetime.time(minute=event.time_min, second=event.time_sec).strftime('%M:%S')


@register.filter
def goal_time(goal: Goal):
    return datetime.time(minute=goal.time_min, second=goal.time_sec).strftime('%M:%S')


@register.filter
def get_lifted_string(disqualification: Disqualification):
    tours = disqualification.tours.all()
    lifted_tours = disqualification.lifted_tours.all()
    if len(lifted_tours) == 0:
        return 'Нет'

    diff = set(tours).difference(set(lifted_tours))
    if len(diff) == 0:
        return 'Да'

    return 'Частично\n' + '\n'.join(map(lambda t: str(t), diff))


@register.filter
def postponements_in_league(team: Team, league: League) -> list[Postponement | None]:
    postponements = team.get_postponements(league)
    league_slots = league.get_postponement_slots()
    common_slots_count = league_slots.common_count
    total_slots_count = league_slots.total_count
    slots = [None for _ in range(1, total_slots_count + 1)]

    common_count = 0
    emergency_count = 0
    for postponement in postponements:
        if postponement.is_emergency:
            slots[common_slots_count + emergency_count] = postponement
            emergency_count += 1
        else:
            if common_count < common_slots_count:
                slots[common_count] = postponement
                common_count += 1
            else:
                slots[common_slots_count + emergency_count] = postponement
                emergency_count += 1

    return slots


@register.filter
def can_be_cancelled_by_user(postponement: Postponement, user: User):
    if not postponement.can_be_cancelled:
        return False

    user_teams = get_user_teams(user)

    return postponement.match.team_home in user_teams or postponement.match.team_guest in user_teams


@register.inclusion_tag('tournament/postponements/postponements_form.html')
def postponements_form(user: User, league: League):
    teams = get_user_teams(user)

    # Выбираем все матчи игрока, которые уже можно играть, но которые еще не были сыграны
    matches = Match.objects.filter(
        Q(team_home__in=teams) | Q(team_guest__in=teams),
        league=league,
        is_played=False,
        numb_tour__date_from__lte=timezone.localdate(),
    )
    available_matches = [match for match in matches if match.can_be_postponed]

    return {
        'matches': available_matches,
        'user': user,
        'league': league,
    }


def get_user_teams(user: User):
    try:
        player = user.user_player
    except:
        return []
    teams = []
    current_team = player.team
    if current_team is not None and (player == current_team.captain or player == current_team.captain_assistant):
        teams.append(current_team)

    owned_teams = Team.objects.filter(owner=user, leagues__championship__is_active=True)
    for team in owned_teams:
        teams.append(team)

    return teams


@register.filter
def previous_rating_rank(team, previous_rating):
    if team not in previous_rating:
        return None

    return previous_rating[team]


@register.simple_tag
def get_season_rating(team, season, seasons_rating):
    if team not in seasons_rating[season]:
        return None

    return seasons_rating[season][team]


@register.filter
def get_season_weight(season, seasons_weights):
    return seasons_weights[season]


@register.filter
def dd_items(dictionary: defaultdict):
    return dictionary.items()


@register.filter
def sorted_by_season(dictionary: defaultdict):
    return sorted(dictionary.items(), key=lambda item: item[0].number)


@register.filter
def sorted_by_league(dictionary: defaultdict):
    return sorted(dictionary.items(), key=lambda item: item[0].id)


@register.filter
def get_item(dictionary, key):
    return dictionary.get(key)


@register.simple_tag
def stats_percentage(stat1, stat2):
    sum = stat1 + stat2
    if sum == 0:
        percentage1 = 0
        percentage2 = 0
    else:
        percentage1 = round(float(stat1) / sum * 100)
        percentage2 = round(float(stat2) / sum * 100)

    return percentage1, percentage2


@register.filter
def user_teams(user: User):
    if not settings.SHOW_USER_TEAM_ICONS:
        return []

    teams = []
    try:
        player = user.user_player
    except:
        player = None

    current_team = None
    if player and player.team:
        player_titles = []
        current_team = player.team
        if user == current_team.owner:
            player_titles.append('Владелец')

        if player == current_team.captain:
            player_titles.append('Капитан')
        elif player == current_team.captain_assistant:
            player_titles.append('Ассистент капитана')
        else:
            player_titles.append('Игрок')

        teams.append(
            {
                'team': player.team,
                'titles': f'{"/".join(player_titles)} команды {player.team}',
            }
        )

    if hasattr(user, 'active_owned_teams'):
        active_owned_teams = user.active_owned_teams
    else:
        active_owned_teams = Team.objects.filter(owner=user, leagues__championship__is_active=True).distinct()
    for owned_team in active_owned_teams:
        if owned_team != current_team:
            teams.append({'team': owned_team, 'titles': f'Владелец команды {owned_team}'})

    return teams


@register.filter
def grade_class(grade):
    """Convert grade to CSS class name for styling"""
    grade_lower = grade.lower()
    if grade_lower == 'b+':
        return 'b-plus'
    return grade_lower


@register.simple_tag
def tournament_timeline(league: League):
    """Calculate tournament timeline data: start_date, end_date, and progress percentage"""
    tours = league.tours.all()
    if not tours.exists():
        return None

    start_date = tours.aggregate(min_date=Min('date_from'))['min_date']
    end_date = tours.aggregate(max_date=Max('date_to'))['max_date']

    if not start_date or not end_date:
        return None

    progress = 0
    total_matches = league.matches_in_league.count()
    played_matches = league.matches_in_league.filter(is_played=True).count()
    today = timezone.now().date()

    if today < start_date:
        progress = 0
    elif played_matches == total_matches:
        progress = 100
    else:
        total_days = (end_date - start_date).days
        if total_days == 0:
            progress = 100 if today >= end_date else (0 if today < start_date else 50)
        else:
            elapsed_days = (today - start_date).days
            progress = max(0, min(100, (elapsed_days / total_days) * 100))
        progress = int(round(progress, 0))

    return {
        'start_date': start_date,
        'end_date': end_date,
        'progress': progress,
    }
