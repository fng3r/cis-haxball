"""Tournament tasks. Default replay ingestion uses the original local engine.

Legacy ingestion, polling and aggregation remain isolated for archived external statistics.
"""

import logging

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Prefetch, Q
from django.utils import timezone

from celery import shared_task

from core.models import UserNicknameHistoryItem
from tournament.models import (
    Group,
    GroupStage,
    League,
    Match,
    MatchReplay,
    MatchReplayStats,
    MatchReplayStatsPlayer,
    MatchReplayStatsStatus,
    Player,
)
from tournament.replay_stats_client import (
    download_replay,
    fetch_analyzer_stats,
    fetch_analyzer_stats_once,
    is_powtorki_url,
    upload_replay_to_analyzer,
)
from tournament.services.achievements import sync_career_achievements

logger = logging.getLogger(__name__)
SUPPORTED_PLAYER_POSITIONS = {
    MatchReplayStatsPlayer.Position.GK,
    MatchReplayStatsPlayer.Position.DM,
    MatchReplayStatsPlayer.Position.AM,
    MatchReplayStatsPlayer.Position.LW,
    MatchReplayStatsPlayer.Position.RW,
    MatchReplayStatsPlayer.Position.ST,
}


def _matches_nickname(player: Player, normalized_nick: str) -> bool:
    if player.nickname and player.nickname.casefold() == normalized_nick:
        return True

    if player.name_id is None:
        return False

    history_items = getattr(player.name, 'prefetched_previous_nicknames', ())
    for history_item in history_items:
        history_nick = (history_item.nickname or '').strip()
        if history_nick.casefold() == normalized_nick:
            return True

    return False


def _resolve_player_app_side(match: Match, nick: str) -> Player | None:
    normalized_nick = nick.casefold()
    previous_nicknames_prefetch = Prefetch(
        'name__usernicknamehistoryitem_set',
        queryset=UserNicknameHistoryItem.objects.only('user_id', 'nickname'),
        to_attr='prefetched_previous_nicknames',
    )

    participants = match.match_participants.select_related('name').prefetch_related(previous_nicknames_prefetch)
    for player in participants:
        if _matches_nickname(player, normalized_nick):
            return player

    users_with_history = User.objects.prefetch_related(
        Prefetch(
            'usernicknamehistoryitem_set',
            queryset=UserNicknameHistoryItem.objects.only('user_id', 'nickname'),
            to_attr='prefetched_previous_nicknames',
        )
    )
    players = Player.objects.select_related('name').prefetch_related(Prefetch('name', queryset=users_with_history))
    for player in players.iterator(chunk_size=1000):
        if _matches_nickname(player, normalized_nick):
            return player

    return None


def _resolve_player(match, nick: str, cache: dict[str, Player | None] | None = None):
    """Resolve player on replay to Player model."""
    key = nick
    if cache is not None and key in cache:
        return cache[key]

    lookup = Q(nickname__iexact=nick) | Q(name__previous_nicknames__nickname__iexact=nick)
    player = match.match_participants.filter(lookup).distinct().first()
    if not player:
        player = Player.objects.filter(lookup).distinct().first()
    if not player:
        player = _resolve_player_app_side(match, nick)

    if cache is not None:
        cache[key] = player
    return player


def _infer_red_is_home(
    match: Match,
    stats: dict,
    participant_team_by_player_id: dict[int, int],
    player_cache: dict[str, Player | None],
) -> bool:
    """
    Infer replay side mapping by resolved players:
    - if known home player appears on blue, it's evidence red_is_home=False
    - if known guest player appears on red, it's evidence red_is_home=False
    Opposite combinations are evidence for red_is_home=True.
    """
    votes_true = 0
    votes_false = 0

    for p in stats.get('players', []):
        side = (p.get('team') or '').strip().lower()
        if side not in {'red', 'blue'}:
            continue

        nick = (p.get('nick') or '').strip()
        if not nick or '(own goal)' in nick:
            continue

        player = _resolve_player(match, nick, cache=player_cache)
        if not player:
            continue

        match_team_id = participant_team_by_player_id.get(player.id)
        if match_team_id not in {match.team_home_id, match.team_guest_id}:
            continue

        metrics = p.get('metrics') or {}
        weight = metrics.get('playedTicks')
        if weight <= 0:
            weight = 1

        is_home_player = match_team_id == match.team_home_id
        is_red_side = side == 'red'
        supports_true = (is_home_player and is_red_side) or (not is_home_player and not is_red_side)

        if supports_true:
            votes_true += weight
        else:
            votes_false += weight

    if votes_true == 0 and votes_false == 0:
        return True
    return votes_true >= votes_false


def _create_replay_stats_from_part(
    match_replay: MatchReplay,
    part_order: int,
    part_label: str,
    red_is_home: bool,
    stats: dict,
    player_cache: dict[str, Player | None] | None = None,
):
    """Create one MatchReplayStats and related MatchReplayStatsPlayer from one API stats object."""
    match = match_replay.match
    red_team_nicks = stats.get('redTeam', [])
    blue_team_nicks = stats.get('blueTeam', [])
    player_ratings = stats.get('playerRatings', {})
    kicks_list = stats.get('kicks', [])
    kicks_red = sum(1 for k in kicks_list if k.get('team', '').lower() == 'red')
    kicks_blue = sum(1 for k in kicks_list if k.get('team', '').lower() == 'blue')
    thirds = stats.get('thirds') or []
    thirds_red = int(thirds[0]) if len(thirds) > 0 and thirds[0] is not None else 0
    thirds_mid = int(thirds[1]) if len(thirds) > 1 and thirds[1] is not None else 0
    thirds_blue = int(thirds[2]) if len(thirds) > 2 and thirds[2] is not None else 0

    part = MatchReplayStats.objects.create(
        match=match,
        match_replay=match_replay,
        part_order=part_order,
        part_label=part_label,
        red_is_home=red_is_home,
        score_red=stats.get('scoreRed', 0),
        score_blue=stats.get('scoreBlue', 0),
        game_ticks=stats.get('gameTicks', 0),
        minutes=stats.get('minutes', 0),
        poss_red=stats.get('possRed', 0),
        poss_blue=stats.get('possBlue', 0),
        shots_red=stats.get('shotsRed', 0),
        shots_blue=stats.get('shotsBlue', 0),
        shots_off_target_red=stats.get('shotsOffTargetRed', 0),
        shots_off_target_blue=stats.get('shotsOffTargetBlue', 0),
        shots_total_red=stats.get('shotsTotalRed', 0),
        shots_total_blue=stats.get('shotsTotalBlue', 0),
        kicks_red=kicks_red,
        kicks_blue=kicks_blue,
        thirds_red=thirds_red,
        thirds_mid=thirds_mid,
        thirds_blue=thirds_blue,
        stadium_name=stats.get('stadiumName', ''),
        red_team_nicks=[n.strip() for n in red_team_nicks],
        blue_team_nicks=[n.strip() for n in blue_team_nicks],
        mvp_nick=(player_ratings.get('mvpNick') or '').strip(),
    )

    # Per-player (skip zero playtime and '* (own goal)' fake players)
    players_data = stats.get('players', [])
    for p in players_data:
        nick = p.get('nick', '').strip()
        if not nick or '(own goal)' in nick:
            continue
        avatar = p.get('avatar')
        metrics = p.get('metrics') or {}
        samples_count = metrics.get('samples') or 0
        if samples_count <= 0:
            continue
        played_ticks = metrics.get('playedTicks')
        raw_position = (metrics.get('position') or '').strip().upper()
        position = raw_position if raw_position in SUPPORTED_PLAYER_POSITIONS else None

        rating_obj = p.get('rating') or {}
        rating = _float_or_none(rating_obj.get('rating'))

        team_key = p.get('team')
        player = _resolve_player(match, nick, cache=player_cache)
        team_obj = part.get_match_team_for_replay_side(team_key)

        MatchReplayStatsPlayer.objects.create(
            replay_stats=part,
            player=player,
            nick=nick,
            avatar=avatar,
            team=team_obj,
            goals=metrics.get('goals', 0),
            assists=metrics.get('assists', 0),
            played_ticks=played_ticks,
            position=position,
            rating=rating,
            shots_total=metrics.get('shotsTotal', 0),
            shots_on_target=metrics.get('shotsOnTarget', 0),
            shots_off_target=metrics.get('shotsOffTarget', 0),
            passes_completed=metrics.get('passesCompleted', 0),
            pass_attempts=metrics.get('passAttempts', 0),
            pass_completion_rate=_float_or_none(metrics.get('passCompletionRate')),
            touches=metrics.get('touches', 0),
            saves=metrics.get('saves', 0),
            clearances=metrics.get('clearances', 0),
            interceptions=metrics.get('interceptions', 0),
            duel_wins=metrics.get('duelWins', 0),
            duel_losses=metrics.get('duelLosses', 0),
            xg=_float_or_none(metrics.get('xg')),
        )
    return part


def _float_or_none(x):
    if x is None:
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _derive_match_replay_status(match: Match) -> tuple[str, str]:
    replays = list(MatchReplay.objects.filter(match=match).values('replay_url', 'status', 'error_message'))
    if not replays:
        return MatchReplayStatsStatus.Status.FAILED, 'No supported replay links for match'

    total = len(replays)
    ready = sum(1 for r in replays if r['status'] == MatchReplay.ReplayStatus.READY)
    awaiting = sum(1 for r in replays if r['status'] == MatchReplay.ReplayStatus.AWAITING_STATS)
    pending = sum(1 for r in replays if r['status'] == MatchReplay.ReplayStatus.PENDING)

    if ready == total:
        status = MatchReplayStatsStatus.Status.SUCCESS
    elif ready > 0:
        status = MatchReplayStatsStatus.Status.PARTIAL
    elif awaiting > 0 or pending > 0:
        status = MatchReplayStatsStatus.Status.PENDING
    else:
        status = MatchReplayStatsStatus.Status.FAILED

    failed_details = [
        f'{r["replay_url"]}: {r["error_message"]}'
        for r in replays
        if r['status'] == MatchReplay.ReplayStatus.FAILED and r['error_message']
    ]
    if failed_details:
        prefix = (
            'Partial failures'
            if status in {MatchReplayStatsStatus.Status.PARTIAL, MatchReplayStatsStatus.Status.PENDING}
            else 'Replay stats fetch failed'
        )
        details = '; '.join(failed_details)
        if len(details) > 3000:
            details = f'{details[:3000]}...'
        return status, f'{prefix}. {details}'

    if status == MatchReplayStatsStatus.Status.PENDING:
        return status, 'Replay uploaded, waiting for analyzer stats'
    if status == MatchReplayStatsStatus.Status.FAILED:
        return status, 'No replay stats available'
    return status, ''


def _rebuild_match_replay_stats(match: Match) -> int:
    """Rebuild MatchReplayStats/MatchReplayStatsPlayer from READY MatchReplay.raw_stats_json."""
    replay_payloads = []
    for replay in MatchReplay.objects.filter(match=match, status=MatchReplay.ReplayStatus.READY).order_by('id'):
        if replay.raw_stats_json:
            replay_payloads.append((replay, list(replay.raw_stats_json)))

    total_created_count = 0
    participant_team_by_player_id = dict(
        match.match_participants.through.objects.filter(match=match).values_list('player_id', 'team_id')
    )
    player_cache: dict[str, Player | None] = {}

    with transaction.atomic():
        MatchReplayStatsPlayer.objects.filter(replay_stats__match=match).delete()
        MatchReplayStats.objects.filter(match=match).delete()

        part_order = 0
        for match_replay, stats_list in replay_payloads:
            for stats_obj in stats_list:
                played_minutes = stats_obj.get('minutes')
                score_red = stats_obj.get('scoreRed')
                score_blue = stats_obj.get('scoreBlue')
                if played_minutes < 1 and (score_red == 0 and score_blue == 0):
                    continue
                match part_order:
                    case 0:
                        part_label = MatchReplayStats.PartLabel.FIRST_HALF
                    case 1:
                        part_label = MatchReplayStats.PartLabel.SECOND_HALF
                    case _:
                        part_label = MatchReplayStats.PartLabel.EXTRA_TIME
                red_is_home = _infer_red_is_home(match, stats_obj, participant_team_by_player_id, player_cache)
                _create_replay_stats_from_part(
                    match_replay,
                    part_order,
                    part_label,
                    red_is_home,
                    stats_obj,
                    player_cache=player_cache,
                )
                part_order += 1
                total_created_count += 1

    return total_created_count


def _update_match_replay_stats_status(match: Match) -> MatchReplayStatsStatus:
    status, _ = MatchReplayStatsStatus.objects.get_or_create(
        match=match,
        defaults={'status': MatchReplayStatsStatus.Status.PENDING},
    )
    final_status, error_message = _derive_match_replay_status(match)
    status.status = final_status
    status.fetched_at = timezone.now()
    status.error_message = error_message
    status.save(update_fields=['status', 'fetched_at', 'error_message'])
    return status


@shared_task
def fetch_legacy_match_replay_stats(match_id: int):
    """
    For a Match: cleanup stats for removed replays; for each replay URL that we don't
    have yet, download from Powtorki, upload to Haxball Analyzer, poll for stats,
    create MatchReplayStats + MatchReplayStatsPlayer. Update MatchReplayStatsStatus.
    """
    match = (
        Match.objects.filter(pk=match_id)
        .select_related('team_home', 'team_guest')
        .prefetch_related('team_home_start', 'team_guest_start')
        .first()
    )
    if not match:
        return {'error': 'Match not found', 'match_id': match_id}

    current_replay_urls = set(match.replays or [])

    # Ensure status exists and set pending
    status, _ = MatchReplayStatsStatus.objects.get_or_create(
        match=match,
        defaults={'status': MatchReplayStatsStatus.Status.PENDING},
    )
    status.status = MatchReplayStatsStatus.Status.PENDING
    status.save(update_fields=['status'])

    # Remove replays no longer in match.replays (CASCADE deletes their MatchReplayStats)
    MatchReplay.objects.filter(match=match).exclude(replay_url__in=current_replay_urls).delete()

    for url in match.replays or []:
        if not is_powtorki_url(url):
            continue
        match_replay, _ = MatchReplay.objects.get_or_create(
            match=match,
            replay_url=url,
            defaults={'status': MatchReplay.ReplayStatus.PENDING},
        )
        if match_replay and match_replay.raw_stats_json:
            stats_list = list(match_replay.raw_stats_json)
            if match_replay.status != MatchReplay.ReplayStatus.READY or match_replay.error_message:
                match_replay.status = MatchReplay.ReplayStatus.READY
                match_replay.error_message = ''
                match_replay.save(update_fields=['status', 'error_message'])
        else:
            analyzer_id = ''
            try:
                replay_file = download_replay(url)
                if replay_file is None:
                    logger.warning('[match_id=%s] Unsupported replay source for %s', match_id, url)
                    match_replay.status = MatchReplay.ReplayStatus.FAILED
                    match_replay.error_message = 'Unsupported replay source'
                    match_replay.save(update_fields=['status', 'error_message'])
                    continue
                logger.info('[match_id=%s] Downloaded replay file from %s', match_id, url)
                analyzer_id = upload_replay_to_analyzer(replay_file)
                logger.info('[match_id=%s] Uploaded replay to analyzer id=%s', match_id, analyzer_id)
                stats_list = fetch_analyzer_stats(analyzer_id)
                logger.info('[match_id=%s] Fetched analyzer stats id=%s', match_id, analyzer_id)
            except TimeoutError as exc:
                logger.warning('[match_id=%s] Stats not ready yet for %s', match_id, url)
                match_replay.analyzer_replay_id = analyzer_id or match_replay.analyzer_replay_id
                match_replay.status = MatchReplay.ReplayStatus.AWAITING_STATS
                match_replay.error_message = f'{type(exc).__name__}: {exc}'
                match_replay.save(update_fields=['analyzer_replay_id', 'status', 'error_message'])
                continue
            except Exception as exc:
                logger.exception('[match_id=%s] Failed to fetch replay stats for %s', match_id, url)
                match_replay.analyzer_replay_id = analyzer_id or match_replay.analyzer_replay_id
                match_replay.status = MatchReplay.ReplayStatus.FAILED
                match_replay.error_message = f'{type(exc).__name__}: {exc}'
                match_replay.save(update_fields=['analyzer_replay_id', 'status', 'error_message'])
                continue
            match_replay, _ = MatchReplay.objects.update_or_create(
                match=match,
                replay_url=url,
                defaults={
                    'analyzer_replay_id': analyzer_id,
                    'raw_stats_json': stats_list,
                    'status': MatchReplay.ReplayStatus.READY,
                    'error_message': '',
                    'fetched_at': timezone.now(),
                },
            )
    total_created_count = _rebuild_match_replay_stats(match)
    status = _update_match_replay_stats_status(match)

    return {'match_id': match_id, 'created_parts': total_created_count, 'status': status.status}


@shared_task
def refresh_awaiting_replay_stats(batch_size: int = 200):
    """
    Periodic task for replays stuck in AWAITING_STATS.
    One stats request per replay (no polling loop). If not ready yet, leave as-is.
    """
    awaiting_replays = list(
        MatchReplay.objects.filter(status=MatchReplay.ReplayStatus.AWAITING_STATS)
        .exclude(analyzer_replay_id='')
        .select_related('match')
        .order_by('id')[:batch_size]
    )

    if not awaiting_replays:
        return {'checked': 0, 'ready': 0, 'matches_rebuilt': 0}

    affected_match_ids = set()
    ready_count = 0

    for replay in awaiting_replays:
        try:
            stats_list = fetch_analyzer_stats_once(replay.analyzer_replay_id)
        except Exception as exc:
            logger.warning(
                '[replay_id=%s match_id=%s] Single-shot stats fetch failed: %s',
                replay.analyzer_replay_id,
                replay.match_id,
                exc,
            )
            continue

        if stats_list is None:
            continue

        replay.raw_stats_json = stats_list
        replay.status = MatchReplay.ReplayStatus.READY
        replay.error_message = ''
        replay.fetched_at = timezone.now()
        replay.save(update_fields=['raw_stats_json', 'status', 'error_message', 'fetched_at'])

        ready_count += 1
        affected_match_ids.add(replay.match_id)

    rebuilt_matches = 0
    for match_id in affected_match_ids:
        match = Match.objects.filter(pk=match_id).first()
        if not match:
            continue
        _rebuild_match_replay_stats(match)
        _update_match_replay_stats_status(match)
        rebuilt_matches += 1

    return {
        'checked': len(awaiting_replays),
        'ready': ready_count,
        'matches_rebuilt': rebuilt_matches,
    }


@shared_task
def sync_stats_achievements(dry_run: bool = False):
    summary = sync_career_achievements(dry_run=dry_run)
    return {
        'processed_players': summary['processed_players'],
        'added_medals': summary['added'],
        'removed_medals': summary['removed'],
        'updated_award_dates': summary['updated_dates'],
    }


@shared_task
def sync_split_groups(league_id: int, group_names: list[str]):
    """Fill split-stage groups from carryover-stage standings.

    The split stage is the league's group stage with a configured carryover;
    `group_names` gives the groups (created if missing) in the order teams are
    dealt into them: table places of the carryover source stage (at run time)
    go top-down, split as evenly as possible. Refuses to run once the stage has
    played matches. Returns per-group team titles.
    """
    from tournament.templatetags.tournament_extras import get_league_table

    league = League.objects.filter(pk=league_id).first()
    if league is None:
        return {'error': 'League not found', 'league_id': league_id}
    if not group_names or len(set(group_names)) != len(group_names):
        return {'error': 'Provide unique non-empty group names', 'league_id': league_id}

    candidates = list(GroupStage.objects.filter(league=league, carryover_from__isnull=False).order_by('order'))
    candidates = [stage for stage in candidates if stage.has_carryover]
    if not candidates:
        return {'error': 'League has no split stage with carryover', 'league_id': league_id}
    if len(candidates) > 1:
        return {'error': 'League has multiple split stages', 'league_id': league_id}
    stage = candidates[0]

    if Match.objects.filter(league=league, stage=stage, is_played=True).exists():
        return {'error': 'Stage already started', 'league_id': league_id, 'stage_id': stage.pk}

    groups = [Group.objects.get_or_create(stage=stage, name=name)[0] for name in group_names]
    teams = [row[0] for row in get_league_table(league, stage.carryover_from, None)]
    if not teams:
        return {'error': 'Source table is empty', 'league_id': league_id, 'stage_id': stage.pk}

    chunk, rest = divmod(len(teams), len(groups))
    with transaction.atomic():
        offset = 0
        summary = {}
        for i, group in enumerate(groups):
            members = teams[offset : offset + chunk + (1 if i < rest else 0)]
            offset += len(members)
            group.teams.set(members)
            summary[group.name] = [team.title for team in members]
        stage.teams.set(teams)

    logger.info('[league_id=%s] Synced %s teams into %s groups', league_id, len(teams), len(groups))
    return {'league_id': league_id, 'stage_id': stage.pk, 'groups': summary}


@shared_task
def fetch_match_replay_stats(match_id: int, force: bool = False):
    """Default ingestion entry point using normalized Replay models."""
    match = Match.objects.filter(pk=match_id).only('is_played').first()
    if match is None:
        return {'error': 'Match not found', 'match_id': match_id}
    if not match.is_played and not force:
        logger.info('[match_id=%s] Skipping replay analysis: match is not marked as played', match_id)
        return {'match_id': match_id, 'skipped': 'Match is not marked as played'}

    from tournament.services.local_replays import ingest_match

    return ingest_match(match_id, force=force)


@shared_task
def reanalyze_replay_recordings(recording_ids):
    from tournament.models import ReplayRecording
    from tournament.services.local_replays import ingest_match

    matches = (
        ReplayRecording.objects.filter(pk__in=recording_ids)
        .order_by('match_id')
        .values_list('match_id', flat=True)
        .distinct()
    )
    return [ingest_match(pk, force=True, recording_ids=recording_ids) for pk in matches]
