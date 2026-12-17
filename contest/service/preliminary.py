"""Round-robin batches, official results and isolated load-test progress."""
from datetime import datetime
from itertools import combinations
import json
import secrets
from uuid import uuid4

from engine.rules import FINALS_RULESET, PARAMS, RULESET, RULESETS

from .arena import retry_attempt
from .domain import (
    DUEL_RULING_LABEL, DUEL_TIE_ISSUE, FINALS_BATCH_ID, FINALS_LADDER_PHASE, LOAD_TEST_ID,
    OFFICIAL_BATCH, TEAM_ID, ZONE, ContestError, encode, require_phase, require_phase_available,
)
from .duels import (
    EffectiveGame, FINALS_FORMAL_GAMES, FORMAL_GAMES, REPLAY_REVIEWS, forfeit_result, formal_maps, insert_plan,
    save_result,
)
from .workbook import DUEL_HEADERS, GAME_HEADERS, RANK_HEADERS, WorkbookError, read_roster, write_workbook


FINALS_GROUPS = ('A', 'B', 'C', 'D')
FINALS_GROUP_SEEDS = {
    'A': (1, 8, 9, 16),
    'B': (2, 7, 10, 15),
    'C': (3, 6, 11, 14),
    'D': (4, 5, 12, 13),
}
FINALS_GROUP_ROUNDS = (
    ((0, 3), (1, 2)),
    ((0, 2), (1, 3)),
    ((0, 1), (2, 3)),
)
FINALS_KNOCKOUT_SLOTS = (
    ('S1', 'playin', 'S1 · 轮空赛（A1 vs B1）'),
    ('P1', 'playin', 'P1 · 附加赛（A2 vs B2）'),
    ('P2', 'playin', 'P2 · 附加赛（C2 vs D2）'),
    ('S2', 'playin', 'S2 · 轮空赛（C1 vs D1）'),
    ('F1', 'qf', 'F1 · 6 进 4（S1负 vs P2胜）'),
    ('F2', 'qf', 'F2 · 6 进 4（S2负 vs P1胜）'),
    ('F3', 'sf', 'F3 · 半决赛 SF1'),
    ('F4', 'sf', 'F4 · 半决赛 SF2'),
    ('F5', 'final', 'F5 · 季军争夺战'),
    ('F6', 'final', 'F6 · 巅峰总决赛'),
)
FINALS_KNOCKOUT_DEPS = (
    ('F1', ('S1', 'loser'), ('P2', 'winner')),
    ('F2', ('S2', 'loser'), ('P1', 'winner')),
    ('F3', ('S1', 'winner'), ('F2', 'winner')),
    ('F4', ('S2', 'winner'), ('F1', 'winner')),
    ('F5', ('F3', 'loser'), ('F4', 'loser')),
    ('F6', ('F3', 'winner'), ('F4', 'winner')),
)
FINALS_TEAM_COUNT = 16
FINALS_TOTAL_MATCHES = 34
_RESOLVED_SLOT_STATUSES = ('finished', 'bye', 'vacant')


_GAME_STATES = ('pending', 'waiting_result', 'waiting_review', 'awaiting_action',
                'unconfirmed', 'effective', 'waived')
_BATCH_RULES = """COALESCE((
    SELECT d.kind FROM duels d WHERE d.batch_id = b.batch_id ORDER BY d.id LIMIT 1
), 'prelim')"""


def _now():
    return datetime.now(ZONE).isoformat(timespec='microseconds')


def _batch(connection, batch_id=OFFICIAL_BATCH):
    return connection.execute(f'''
        SELECT b.*, {_BATCH_RULES} AS rules FROM prelim_batches b WHERE b.batch_id = ?
    ''', (batch_id,)).fetchone()


def _planned_batch(connection):
    batch = _batch(connection)
    if batch is None or batch['planned_at'] is None:
        raise ContestError(409, 'PRELIM_NOT_PLANNED', '请先创建初赛单循环')
    return batch


def _settled_batch(connection):
    batch = _planned_batch(connection)
    pending = connection.execute('''
        SELECT 1 FROM duels WHERE batch_id = ? AND result IS NULL LIMIT 1
    ''', (batch['batch_id'],)).fetchone()
    if pending is not None:
        raise ContestError(409, 'PRELIM_INCOMPLETE', '初赛单循环还有未结算的对决')
    return batch


def _withdrawn_teams(connection, batch_id):
    return {row['team_id'] for row in connection.execute(
        'SELECT team_id FROM prelim_withdrawals WHERE batch_id = ?', (batch_id,),
    )}


def _read_teams(data, *, allow_ranking=False, limit=None):
    try:
        records = read_roster(data, allow_ranking=allow_ranking)
    except WorkbookError as error:
        raise ContestError(400, 'INVALID_ROSTER', str(error)) from error
    if limit is not None:
        records = records[:limit]
    teams, seen = [], set()
    for row, team, name in records:
        if not TEAM_ID.fullmatch(team):
            raise ContestError(400, 'INVALID_ROSTER', f'「队伍」第 {row} 行的队伍编号应为 team 加三位数字')
        if team in seen:
            raise ContestError(400, 'INVALID_ROSTER', f'「队伍」第 {row} 行的队伍编号 {team} 重复')
        seen.add(team)
        teams.append({'team_id': team, 'name': name})
    if not teams:
        raise ContestError(400, 'INVALID_ROSTER', '「队伍」表没有参赛队伍')
    return teams


def _is_finals_roster(roster):
    return (isinstance(roster, list) and len(roster) == FINALS_TEAM_COUNT
            and all(isinstance(team, dict) and 'seed' in team and 'group' in team for team in roster))


def _seed_group(seed):
    for group, seeds in FINALS_GROUP_SEEDS.items():
        if seed in seeds:
            return group
    raise ValueError(f'无效种子位: {seed}')


def _finals_roster(teams):
    if len(teams) != FINALS_TEAM_COUNT:
        raise ContestError(400, 'INVALID_TEAM_SELECTION', f'决赛对战必须包含且仅包含初赛前 {FINALS_TEAM_COUNT} 名队伍')
    return [
        {'team_id': team['team_id'], 'name': team.get('name', ''), 'seed': seed, 'group': _seed_group(seed)}
        for seed, team in enumerate(teams, 1)
    ]


def _selected_teams(selection):
    if selection.keys() not in ({'range'}, {'teams'}):
        raise ContestError(400, 'INVALID_TEAM_SELECTION', '请选择编号范围或手动添加队伍')
    by_range = 'range' in selection
    teams = selection['range' if by_range else 'teams']
    if (not isinstance(teams, list) or not teams
            or any(not isinstance(team, str) or not TEAM_ID.fullmatch(team) for team in teams)):
        raise ContestError(400, 'INVALID_TEAM_SELECTION', '队伍编号应为 team 加三位数字')
    if by_range:
        if len(teams) != 2 or teams[0] > teams[1]:
            raise ContestError(400, 'INVALID_TEAM_SELECTION', '请填写有效的起始和结束编号，起始编号不能大于结束编号')
        start, end = (int(team[4:]) for team in teams)
        teams = [f'team{number:03d}' for number in range(start, end + 1)]
    elif len(set(teams)) != len(teams):
        raise ContestError(400, 'INVALID_TEAM_SELECTION', '队伍编号不能重复')
    return [{'team_id': team, 'name': ''} for team in teams]


def _team_ids(teams):
    return {team['team_id'] for team in teams}


def _save_official_roster(connection, teams):
    connection.execute('''
        INSERT INTO prelim_batches (batch_id, roster) VALUES (?, ?)
        ON CONFLICT (batch_id) DO UPDATE SET roster = excluded.roster
    ''', (OFFICIAL_BATCH, encode(teams)))


def _plan_batch(connection, batch, pools, *, rules=RULESET):
    batch_id = batch['batch_id']
    prefix = rules if batch_id == OFFICIAL_BATCH else 'load'
    teams = [team['team_id'] for team in json.loads(batch['roster'])]
    maps = formal_maps(pools, rules) if len(teams) > 1 else ()
    for a, b in combinations(teams, 2):
        sides = [a, b] if secrets.randbelow(2) == 0 else [b, a]
        body = {'duel_id': f'duel-{prefix}-{uuid4().hex}', 'rules': rules, 'sides': sides}
        insert_plan(connection, rules, body, maps, batch_id=batch_id)
    connection.execute('UPDATE prelim_batches SET planned_at = ? WHERE batch_id = ?', (_now(), batch_id))


def _plan_finals_group_stage(connection, batch_id, roster, pools):
    maps = formal_maps(pools, FINALS_RULESET)
    by_group = {group: [] for group in FINALS_GROUPS}
    for team in roster:
        by_group[team['group']].append(team['team_id'])
    for round_no, pairs in enumerate(FINALS_GROUP_ROUNDS, 1):
        for group in FINALS_GROUPS:
            g_teams = by_group[group]
            for pair_no, (i0, i1) in enumerate(pairs, 1):
                slot_id = f'G{group}_R{round_no}_{pair_no}'
                a, b = g_teams[i0], g_teams[i1]
                first_bots = [b, a] if secrets.randbelow(2) else [a, b]
                body = {'duel_id': f'duel-finals-{uuid4().hex}', 'rules': FINALS_RULESET,
                        'sides': [a, b], 'slot': slot_id}
                insert_plan(connection, FINALS_RULESET, body, maps, batch_id=batch_id, first_bots=first_bots)
    connection.execute('UPDATE prelim_batches SET planned_at = ? WHERE batch_id = ?', (_now(), batch_id))


def _finals_batch_maps(connection, batch_id):
    first = connection.execute('SELECT id FROM duels WHERE batch_id = ? ORDER BY id LIMIT 1', (batch_id,)).fetchone()
    if first is None:
        return ()
    rows = connection.execute(
        'SELECT map FROM games WHERE duel = ? AND ordinal % 2 = 1 ORDER BY ordinal', (first['id'],),
    ).fetchall()
    return [json.loads(row['map']) for row in rows]


def _evaluate_finals_bracket(connection, batch, roster, *, blocked_duels=None, schedule=False):
    batch_id = batch['batch_id']
    stopped = batch['stopped_at'] is not None
    blocked_duels = blocked_duels or set()
    by_group = {group: [] for group in FINALS_GROUPS}
    team_meta = {}
    for team in roster:
        by_group[team['group']].append(team)
        team_meta[team['team_id']] = team
    for group in FINALS_GROUPS:
        by_group[group].sort(key=lambda item: item['seed'])

    maps_cache = None

    def schedule_duel(slot_id, team_a, team_b):
        nonlocal maps_cache
        if maps_cache is None:
            maps_cache = _finals_batch_maps(connection, batch_id)
        first_bots = [team_b, team_a] if secrets.randbelow(2) else [team_a, team_b]
        body = {'duel_id': f'duel-finals-{uuid4().hex}', 'rules': FINALS_RULESET,
                'sides': [team_a, team_b], 'slot': slot_id}
        insert_plan(connection, FINALS_RULESET, body, maps_cache, batch_id=batch_id, first_bots=first_bots)

    while True:
        duel_rows = connection.execute('''
            SELECT id, duel_id, submission, result, awaiting_ruling, ruling IS NOT NULL AS ruled, closed_at
            FROM duels WHERE batch_id = ? ORDER BY id
        ''', (batch_id,)).fetchall()
        duel_by_slot = {}
        for row in duel_rows:
            sub = json.loads(row['submission'])
            slot = sub.get('slot')
            if slot:
                duel_by_slot[slot] = (row, sub)

        runs_by_duel = {}
        score_diffs = {}
        run_rows = connection.execute('''
            SELECT d.duel_id, d.result IS NOT NULL AS settled, d.closed_at,
                   g.ordinal, g.bots, r.run_id, r.submission, r.arena_result,
                   r.review, r.issue, r.manifest, r.ruling
            FROM duels d JOIN games g ON g.duel = d.id JOIN current_runs r ON r.game = g.id
            WHERE d.batch_id = ? ORDER BY d.id, g.ordinal
        ''', (batch_id,)).fetchall()
        for rrow in run_rows:
            duel_id = rrow['duel_id']
            arena_state = json.loads(rrow['arena_result']).get('state') if rrow['arena_result'] else None
            rstatus = rrow['review'] or arena_state or rrow['submission']
            if rrow['settled'] and rrow['review'] is None:
                rstatus = 'waived'
            elif not rrow['settled'] and rrow['closed_at'] is not None and rrow['review'] is None:
                rstatus = 'cancelled'
            winner, score = None, None
            if rrow['review'] == 'effective' and rrow['manifest']:
                eg = EffectiveGame.from_row(rrow)
                winner = eg.winner
                rec = eg.manifest['result']
                score = dict(zip(eg.teams, rec['score']))
                if rec.get('turns') == PARAMS['max_turns']:
                    bucket = score_diffs.setdefault(duel_id, {})
                    t0, t1 = eg.teams
                    s0, s1 = rec['score']
                    bucket[t0] = bucket.get(t0, 0) + (s0 - s1)
                    bucket[t1] = bucket.get(t1, 0) + (s1 - s0)
            runs_by_duel.setdefault(duel_id, []).append({
                'ordinal': rrow['ordinal'], 'run_id': rrow['run_id'], 'bots': json.loads(rrow['bots']),
                'status': rstatus, 'review': rrow['review'], 'winner': winner, 'score': score,
                'issue': rrow['issue'], 'has_replay': rrow['review'] in REPLAY_REVIEWS,
            })

        def build_slot(slot_id, stage, label, team_a, team_b, *, group_name=None, round_no=None, upstream_ready=False):
            pair = duel_by_slot.get(slot_id)
            if pair is None:
                if upstream_ready:
                    if team_a and team_b:
                        if stopped:
                            status, winner, loser = 'stopped', None, None
                        else:
                            status, winner, loser = 'pending', None, None
                    elif team_a or team_b:
                        status, winner, loser = 'bye', team_a or team_b, None
                    else:
                        status, winner, loser = 'vacant', None, None
                else:
                    status, winner, loser = ('stopped' if stopped else 'pending'), None, None
                return {
                    'slot_id': slot_id, 'stage': stage, 'group_name': group_name, 'round_no': round_no,
                    'label': label, 'team_a': team_a, 'team_b': team_b, 'duel_id': None, 'status': status,
                    'winner': winner, 'loser': loser, 'games_won': {}, 'games_lost': {},
                    'games_done': 0, 'games_total': 0, 'outcome': None, 'reason': None,
                    'awaiting_ruling': False, 'has_issue': False, 'runs': [],
                }

            drow, sub = pair
            duel_id = drow['duel_id']
            a, b = sub['sides']
            duel_runs = runs_by_duel.get(duel_id, [])
            games_total = len(duel_runs) or FINALS_FORMAL_GAMES
            games_won, games_lost = {a: 0, b: 0}, {a: 0, b: 0}
            outcome, reason, winner, loser, games_done = None, None, None, None, 0
            if drow['result'] is not None:
                res = json.loads(drow['result'])
                games_won, games_lost = res['games_won'], res['games_lost']
                outcome = res['outcome']
                reason = _result_reason(res, drow['ruled'])
                winner = res['winner'] if outcome == 'win' else None
                loser = (b if winner == a else a) if winner is not None else None
                status, games_done = 'finished', games_total
            else:
                status = 'stopped' if drow['closed_at'] is not None else 'running'
                for r in duel_runs:
                    if r['review'] == 'effective':
                        games_done += 1
                        if r['winner'] == a:
                            games_won[a] += 1
                            games_lost[b] += 1
                        elif r['winner'] == b:
                            games_won[b] += 1
                            games_lost[a] += 1
                        else:
                            games_lost[a] += 1
                            games_lost[b] += 1
                    elif r['review'] == 'build_failed':
                        games_done += 1
            return {
                'slot_id': slot_id, 'stage': stage, 'group_name': group_name, 'round_no': round_no,
                'label': label, 'team_a': a, 'team_b': b, 'duel_id': duel_id, 'status': status,
                'winner': winner, 'loser': loser, 'games_won': games_won, 'games_lost': games_lost,
                'games_done': games_done, 'games_total': games_total, 'outcome': outcome, 'reason': reason,
                'awaiting_ruling': bool(drow['awaiting_ruling']),
                'has_issue': duel_id in blocked_duels, 'runs': duel_runs,
            }

        matches = {}
        for round_no, pairs in enumerate(FINALS_GROUP_ROUNDS, 1):
            for group in FINALS_GROUPS:
                g_teams = by_group[group]
                for pair_no, (i0, i1) in enumerate(pairs, 1):
                    slot_id = f'G{group}_R{round_no}_{pair_no}'
                    matches[slot_id] = build_slot(
                        slot_id, 'group', f'{group}组 R{round_no}',
                        g_teams[i0]['team_id'], g_teams[i1]['team_id'],
                        group_name=group, round_no=round_no, upstream_ready=True,
                    )

        groups_payload = {}
        standings = {}
        group_done = {}
        for group in FINALS_GROUPS:
            stats = {
                t['team_id']: {'team_id': t['team_id'], 'name': t['name'], 'seed': t['seed'], 'group': group,
                               'mw': 0, 'ml': 0, 'gw': 0, 'gl': 0, 'score_diff': 0, 'played': 0}
                for t in by_group[group]
            }
            g_matches = [m for m in matches.values() if m['stage'] == 'group' and m['group_name'] == group]
            finished_cnt = 0
            for m in g_matches:
                if m['status'] != 'finished':
                    continue
                finished_cnt += 1
                a, b = m['team_a'], m['team_b']
                diffs = score_diffs.get(m['duel_id'], {})
                for tid in (a, b):
                    s = stats[tid]
                    s['played'] += 1
                    s['gw'] += m['games_won'].get(tid, 0)
                    s['gl'] += m['games_lost'].get(tid, 0)
                    s['score_diff'] += diffs.get(tid, 0)
                if m['winner'] in stats:
                    stats[m['winner']]['mw'] += 1
                    stats[m['loser']]['ml'] += 1
                else:
                    stats[a]['ml'] += 1
                    stats[b]['ml'] += 1
            ordered = sorted(
                stats.values(),
                key=lambda s: (-s['mw'], -(s['gw'] - s['gl']), -s['gw'], -s['score_diff'], s['seed']),
            )
            standings[group] = ordered
            group_done[group] = finished_cnt == 6
            groups_payload[group] = {
                'done': group_done[group], 'finished_matches': finished_cnt,
                'total_matches': 6, 'standings': ordered,
            }

        scheduled_any = False
        ko_meta = {slot_id: (stage, label) for slot_id, stage, label in FINALS_KNOCKOUT_SLOTS}
        playin_sources = (
            ('S1', group_done['A'] and group_done['B'],
             standings['A'][0]['team_id'] if group_done['A'] else None,
             standings['B'][0]['team_id'] if group_done['B'] else None),
            ('P1', group_done['A'] and group_done['B'],
             standings['A'][1]['team_id'] if group_done['A'] else None,
             standings['B'][1]['team_id'] if group_done['B'] else None),
            ('P2', group_done['C'] and group_done['D'],
             standings['C'][1]['team_id'] if group_done['C'] else None,
             standings['D'][1]['team_id'] if group_done['D'] else None),
            ('S2', group_done['C'] and group_done['D'],
             standings['C'][0]['team_id'] if group_done['C'] else None,
             standings['D'][0]['team_id'] if group_done['D'] else None),
        )
        for slot_id, ready, team_a, team_b in playin_sources:
            stage, label = ko_meta[slot_id]
            if schedule and not stopped and ready and slot_id not in duel_by_slot and team_a and team_b:
                schedule_duel(slot_id, team_a, team_b)
                scheduled_any = True
            matches[slot_id] = build_slot(slot_id, stage, label, team_a if ready else None,
                                          team_b if ready else None, upstream_ready=ready)

        for slot_id, (src_a, field_a), (src_b, field_b) in FINALS_KNOCKOUT_DEPS:
            stage, label = ko_meta[slot_id]
            ma, mb = matches[src_a], matches[src_b]
            ready = ma['status'] in _RESOLVED_SLOT_STATUSES and mb['status'] in _RESOLVED_SLOT_STATUSES
            team_a = ma[field_a] if ready else None
            team_b = mb[field_b] if ready else None
            if schedule and not stopped and ready and slot_id not in duel_by_slot and team_a and team_b:
                schedule_duel(slot_id, team_a, team_b)
                scheduled_any = True
            matches[slot_id] = build_slot(slot_id, stage, label, team_a, team_b, upstream_ready=ready)

        if not scheduled_any:
            break

    # Aggregate 1-16 rankings across all settled matches
    totals = {t['team_id']: {'mw': 0, 'ml': 0, 'gw': 0, 'gl': 0, 'score_diff': 0} for t in roster}
    for m in matches.values():
        if m['status'] != 'finished':
            continue
        a, b = m['team_a'], m['team_b']
        diffs = score_diffs.get(m['duel_id'], {})
        for tid in (a, b):
            if tid in totals:
                totals[tid]['gw'] += m['games_won'].get(tid, 0)
                totals[tid]['gl'] += m['games_lost'].get(tid, 0)
                totals[tid]['score_diff'] += diffs.get(tid, 0)
        if m['winner'] in totals:
            totals[m['winner']]['mw'] += 1
            if m['loser'] in totals:
                totals[m['loser']]['ml'] += 1
        else:
            if a in totals:
                totals[a]['ml'] += 1
            if b in totals:
                totals[b]['ml'] += 1

    def sort_ids(ids):
        valid = [tid for tid in ids if tid and tid in totals]
        return sorted(valid, key=lambda tid: (
            -totals[tid]['mw'], -(totals[tid]['gw'] - totals[tid]['gl']),
            -totals[tid]['gw'], -totals[tid]['score_diff'], team_meta[tid]['seed'],
        ))

    def rank_item(rank, tid, tag):
        if not tid or tid not in team_meta:
            return {'rank': rank, 'team_id': None, 'name': '', 'seed': None, 'tag': tag,
                    'mw': 0, 'ml': 0, 'gw': 0, 'gl': 0, 'score_diff': 0}
        t = team_meta[tid]
        return {'rank': rank, 'team_id': tid, 'name': t['name'], 'seed': t['seed'], 'tag': tag, **totals[tid]}

    f6, f5 = matches['F6'], matches['F5']
    rankings = [
        rank_item(1, f6['winner'], '冠军'),
        rank_item(2, f6['loser'], '亚军'),
        rank_item(3, f5['winner'], '季军'),
        rank_item(4, f5['loser'], '殿军'),
    ]
    qf_losers = sort_ids([matches['F1']['loser'], matches['F2']['loser']])
    pi_losers = sort_ids([matches['P1']['loser'], matches['P2']['loser']])
    all_groups_done = all(group_done.values())
    g3rd = sort_ids([standings[g][2]['team_id'] for g in FINALS_GROUPS]) if all_groups_done else []
    g4th = sort_ids([standings[g][3]['team_id'] for g in FINALS_GROUPS]) if all_groups_done else []
    for idx in range(2):
        rankings.append(rank_item(5 + idx, qf_losers[idx] if idx < len(qf_losers) else None, '6强'))
    for idx in range(2):
        rankings.append(rank_item(7 + idx, pi_losers[idx] if idx < len(pi_losers) else None, '附加赛'))
    for idx in range(4):
        rankings.append(rank_item(9 + idx, g3rd[idx] if idx < len(g3rd) else None, '小组3'))
    for idx in range(4):
        rankings.append(rank_item(13 + idx, g4th[idx] if idx < len(g4th) else None, '小组4'))

    finished_matches = sum(1 for m in matches.values() if m['status'] in _RESOLVED_SLOT_STATUSES)
    all_resolved = finished_matches == FINALS_TOTAL_MATCHES
    if stopped:
        current_stage = '已终止'
    elif all_resolved:
        current_stage = '全部完赛'
    else:
        current_stage = '小组单循环'
        for stage, label in (('final', '冠军 & 季军赛'), ('sf', '半决赛'),
                             ('qf', '6 进 4'), ('playin', '双轨附加赛'), ('group', '小组单循环')):
            if any(m['stage'] == stage and m['status'] == 'running' for m in matches.values()):
                current_stage = label
                break

    games_per_match = len(maps_cache or _finals_batch_maps(connection, batch_id)) * 2 or FINALS_FORMAL_GAMES
    return {
        'expected_matches': FINALS_TOTAL_MATCHES,
        'expected_games': FINALS_TOTAL_MATCHES * games_per_match,
        'finished_matches': finished_matches,
        'all_resolved': all_resolved,
        'current_stage': current_stage,
        'groups': groups_payload,
        'matches': matches,
        'rankings': rankings,
    }


def advance_finals_batch(connection, batch_id):
    """Advance next-round duels when a duel inside a finals batch settles."""
    batch = _batch(connection, batch_id)
    if batch is None or batch['stopped_at'] is not None:
        return
    roster = json.loads(batch['roster'])
    if not _is_finals_roster(roster):
        return
    _evaluate_finals_bracket(connection, batch, roster, schedule=True)


def _validate_load_test_id(batch_id, *, allow_finals=True):
    valid = isinstance(batch_id, str) and (
        bool(LOAD_TEST_ID.fullmatch(batch_id))
        or (allow_finals and bool(FINALS_BATCH_ID.fullmatch(batch_id)))
    )
    if not valid:
        raise ContestError(400, 'INVALID_LOAD_TEST_ID', '批次编号格式为 load- 或 finals- 加 1 至 40 位字母、数字、下划线或连字符')


def _load_batch(connection, batch_id):
    batch = _batch(connection, batch_id)
    if batch is None or batch['rules'] not in RULESETS:
        raise ContestError(404, 'LOAD_TEST_NOT_FOUND', '压测批次不存在')
    return batch


def _game_state(row):
    if row['review'] == 'effective':
        return 'effective'
    if row['settled']:
        return 'waived'
    if row['closed_at'] is not None:
        return 'cancelled'
    if row['review'] in ('held', 'void', 'build_failed', 'awaiting_ruling') or row['submission'] == 'rejected':
        return 'awaiting_action'
    if row['has_result']:
        return 'waiting_review'
    if row['submission'] in ('unconfirmed', 'resend'):
        return 'unconfirmed'
    if row['submission'] in ('sending', 'accepted'):
        return 'waiting_result'
    return 'pending'


def _progress(connection, batch_id=OFFICIAL_BATCH):
    official = batch_id == OFFICIAL_BATCH
    batch = _batch(connection, batch_id) if official else _load_batch(connection, batch_id)
    games = dict.fromkeys(_GAME_STATES, 0)
    duels = {'total': 0, 'settled': 0, 'awaiting_action': 0, 'pending': 0}
    if not official:
        games['cancelled'] = duels['cancelled'] = 0
    attention = []
    blocked = set()
    last_settled = ''
    for row in connection.execute('''
        SELECT duel_id, result IS NOT NULL AS settled, closed_at, awaiting_ruling
        FROM duels WHERE batch_id = ? ORDER BY id
    ''', (batch_id,)):
        duels['total'] += 1
        if row['settled']:
            duels['settled'] += 1
            last_settled = max(last_settled, row['closed_at'])
        elif row['closed_at'] is not None:
            duels['cancelled'] += 1
        elif row['awaiting_ruling']:
            blocked.add(row['duel_id'])
            attention.append({'duel_id': row['duel_id'], 'issue': DUEL_TIE_ISSUE})

    for row in connection.execute('''
        SELECT d.duel_id, d.result IS NOT NULL AS settled, d.closed_at, g.ordinal, r.run_id, r.submission,
               r.review, r.issue, r.arena_result IS NOT NULL AS has_result
        FROM duels d JOIN games g ON g.duel = d.id JOIN current_runs r ON r.game = g.id
        WHERE d.batch_id = ? ORDER BY d.id, g.ordinal
    ''', (batch_id,)):
        state = _game_state(row)
        games[state] += 1
        if state in ('awaiting_action', 'unconfirmed') or (state == 'waiting_result' and row['issue']):
            blocked.add(row['duel_id'])
            issue = '构建结论已确认，等待前局处理' if row['review'] == 'build_failed' else row['issue'] or '交付未确认'
            attention.append({'duel_id': row['duel_id'], 'run_id': row['run_id'], 'ordinal': row['ordinal'],
                              'issue': issue, 'retryable': row['review'] == 'void'})
    duels['awaiting_action'] = len(blocked)
    duels['pending'] = duels['total'] - duels['settled'] - duels['awaiting_action'] - duels.get('cancelled', 0)
    games['total'] = sum(games.values())

    roster = json.loads(batch['roster']) if batch else []
    is_finals = not official and _is_finals_roster(roster)
    bracket = _evaluate_finals_bracket(connection, batch, roster, blocked_duels=blocked) if is_finals else None
    if is_finals:
        duels['total'] = bracket['expected_matches']
        duels['settled'] = bracket['finished_matches']
        duels['pending'] = max(0, duels['total'] - duels['settled'] - duels['awaiting_action'] - duels.get('cancelled', 0))
        games['expected_total'] = bracket['expected_games']

    if batch is None or batch['rules'] not in RULESETS or (official and batch['rules'] != RULESET):
        state = 'empty'
    elif batch['stopped_at'] is not None:
        state = 'stopped'
    elif batch['confirmed_at'] is not None:
        state = 'confirmed'
    elif batch['planned_at'] is None:
        state = 'roster_imported'
    elif (bracket['all_resolved'] if is_finals else duels['total'] == duels['settled']):
        state = 'awaiting_confirmation' if official else 'finished'
    else:
        state = 'running'

    withdrawn = _withdrawn_teams(connection, batch_id)
    for team in roster:
        team['withdrawn'] = team['team_id'] in withdrawn
    attempts = connection.execute('''
        SELECT COALESCE(SUM(r.attempt > 1), 0) AS retries, COALESCE(SUM(r.review = 'void'), 0) AS voided
        FROM duels d JOIN games g ON g.duel = d.id JOIN runs r ON r.game = g.id WHERE d.batch_id = ?
    ''', (batch_id,)).fetchone()
    result = {'state': state, 'teams': roster, 'duels': duels, 'games': games,
              'attempts': dict(attempts), 'attention': attention}
    if official:
        result['confirmed_at'] = batch['confirmed_at'] if batch else None
    else:
        planned_at = batch['planned_at']
        stopped_at = batch['stopped_at']
        finished_at = last_settled if state == 'finished' else None
        elapsed = (datetime.fromisoformat(finished_at or stopped_at or _now())
                   - datetime.fromisoformat(planned_at)).total_seconds()
        result.update(batch_id=batch_id, rules=batch['rules'], planned_at=planned_at,
                      finished_at=finished_at, stopped_at=stopped_at,
                      elapsed_seconds=round(max(0, elapsed), 3),
                      duels_per_minute=round(60 * duels['settled'] / elapsed, 2) if elapsed > 0 else 0)
        if is_finals:
            result['mode'] = 'finals'
            result['bracket'] = bracket
    return result


def _result_reason(result, ruled):
    if ruled:
        return DUEL_RULING_LABEL.format(result['reason'])
    if 'reason' in result:
        return result['reason']
    if 'build_run_id' in result:
        return '构建双败' if result['outcome'] == 'double_loss' else '构建失败'
    if result['outcome'] == 'double_loss':
        return '全部预定局双败'
    return result.get('tiebreak', '胜局数')


def _summarize_results(connection, batch, *, include_details=False):
    wins = dict.fromkeys((team['team_id'] for team in json.loads(batch['roster'])), 0)
    losses = wins.copy()
    duel_rows, effective = [], set()
    for row in connection.execute('''
        SELECT d.duel_id, d.submission, d.result, d.ruling IS NOT NULL AS ruled
        FROM duels d WHERE d.batch_id = ? ORDER BY d.id
    ''', (batch['batch_id'],)):
        a, b = json.loads(row['submission'])['sides']
        result = json.loads(row['result'])
        won, lost = result['games_won'], result['games_lost']
        for team in (a, b):
            wins[team] += won[team]
            losses[team] += lost[team]
        if include_details:
            duel_id = row['duel_id']
            duel_rows.append((duel_id, a, b, won[a], lost[a], won[b], lost[b], result['outcome'],
                              result['winner'], _result_reason(result, row['ruled']), result.get('build_run_id')))
            effective.update((duel_id, run_id) for run_id in result['runs'])

    order = sorted(wins, key=lambda team: (-wins[team], losses[team], team))
    ranking = [(rank, team, wins[team], losses[team]) for rank, team in enumerate(order, 1)]
    return ranking, duel_rows, effective


def _game_rows(connection, batch_id, effective):
    """Stream the confirmed game rows inside the export's read transaction."""
    for row in connection.execute('''
        SELECT d.duel_id, g.ordinal, r.run_id, r.manifest, r.ruling FROM duels d
        JOIN games g ON g.duel = d.id JOIN current_runs r ON r.game = g.id
        WHERE d.batch_id = ? AND r.review = 'effective' ORDER BY d.id, g.ordinal
    ''', (batch_id,)):
        key = row['duel_id'], row['run_id']
        if key in effective:
            game = EffectiveGame.from_row(row)
            yield row['duel_id'], game.ordinal, game.run_id, game.winner, game.ruling['reason'] if game.ruling else None
            effective.remove(key)
    if effective:
        raise ContestError(500, 'PRELIM_RUN_MISSING', '已确认的赛果引用了缺失的有效执行')


class Preliminary:
    def __init__(self, database, maps, phase):
        self.database, self.maps = database, maps
        self.phase = phase

    def import_roster(self, data):
        teams = _read_teams(data)
        with self.database.transaction() as connection:
            batch = _batch(connection)
            if batch is not None and batch['planned_at'] is not None:
                if teams != json.loads(batch['roster']):
                    raise ContestError(409, 'ROSTER_FROZEN', '单循环已创建，参赛名单已冻结')
            else:
                _save_official_roster(connection, teams)
            return _progress(connection)

    def plan(self, selection=None):
        teams = _selected_teams(selection) if selection is not None else None
        with self.database.transaction() as connection:
            batch = _batch(connection)
            existing = json.loads(batch['roster']) if batch is not None else []
            if batch is not None and batch['planned_at'] is not None:
                if teams is not None and _team_ids(teams) != _team_ids(existing):
                    raise ContestError(409, 'ROSTER_FROZEN', '单循环已创建，参赛名单已冻结')
                return _progress(connection)
            if batch is None and teams is None:
                raise ContestError(409, 'ROSTER_REQUIRED', '请先配置参赛队伍')
            require_phase(connection, self.phase, 'prelim')
            if teams is not None:
                by_id = {team['team_id']: team for team in existing}
                _save_official_roster(connection, [by_id.get(team['team_id'], team) for team in teams])
                batch = _batch(connection)
            _plan_batch(connection, batch, self.maps)
            return _progress(connection)

    def progress(self):
        with self.database.transaction(write=False) as connection:
            return _progress(connection)

    def retry(self, run_id, *, load_test_id=None):
        if load_test_id is not None:
            _validate_load_test_id(load_test_id)
        batch_id = OFFICIAL_BATCH if load_test_id is None else load_test_id
        with self.database.transaction() as connection:
            replacement = retry_attempt(connection, run_id, batch_id=batch_id)
            return dict(_progress(connection, batch_id), retry_run_id=replacement)

    def start_load_test(self, batch_id, data, *, rules=None, mode=None):
        is_finals = mode == 'finals'
        if mode is not None and mode not in ('round_robin', 'finals'):
            raise ContestError(400, 'INVALID_BATCH_MODE', '不支持的批次模式')
        _validate_load_test_id(batch_id, allow_finals=is_finals)
        if rules is not None and rules not in RULESETS:
            raise ContestError(400, 'INVALID_RULES', '批量对战须使用当前赛题规则（prelim 或 finals）')
        if is_finals:
            if rules is not None and rules != FINALS_RULESET:
                raise ContestError(400, 'INVALID_RULES', '决赛对战须使用 finals 规则')
            target_rules = FINALS_RULESET
        else:
            target_rules = rules or RULESET
        from_selection = isinstance(data, dict)
        teams = _selected_teams(data) if from_selection else _read_teams(
            data, allow_ranking=is_finals, limit=FINALS_TEAM_COUNT if is_finals else None,
        )
        if is_finals:
            teams = _finals_roster(teams)
        elif len(teams) < 2:
            code = 'INVALID_TEAM_SELECTION' if from_selection else 'INVALID_ROSTER'
            raise ContestError(400, code, '压测至少需要两支队伍')
        with self.database.transaction() as connection:
            batch = _batch(connection, batch_id)
            if batch is None:
                if is_finals:
                    if self.phase not in (FINALS_LADDER_PHASE, FINALS_RULESET):
                        raise ContestError(409, 'PHASE_INACTIVE', '仅在 finals-ladder 或 finals 赛程下允许启动决赛对战')
                    connection.execute('INSERT INTO prelim_batches (batch_id, roster) VALUES (?, ?)',
                                       (batch_id, encode(teams)))
                    _plan_finals_group_stage(connection, batch_id, teams, self.maps)
                else:
                    if rules is None:
                        require_phase(connection, self.phase, 'prelim', load_test=True)
                    else:
                        require_phase_available(connection, target_rules, load_test=True)
                    connection.execute('INSERT INTO prelim_batches (batch_id, roster) VALUES (?, ?)',
                                       (batch_id, encode(teams)))
                    _plan_batch(connection, _batch(connection, batch_id), self.maps, rules=target_rules)
            else:
                existing = json.loads(batch['roster'])
                if is_finals or _is_finals_roster(existing):
                    same_teams = (is_finals and _is_finals_roster(existing)
                                  and [t['team_id'] for t in teams] == [t['team_id'] for t in existing])
                else:
                    same_teams = _team_ids(teams) == _team_ids(existing) if from_selection else teams == existing
                if not same_teams or batch['rules'] != target_rules:
                    raise ContestError(409, 'LOAD_TEST_CONFLICT', '批次编号已用于不同的队伍或规则')
            return _progress(connection, batch_id)

    def load_test_progress(self, batch_id):
        _validate_load_test_id(batch_id)
        with self.database.transaction(write=False) as connection:
            return _progress(connection, batch_id)

    def stop_load_test(self, batch_id):
        _validate_load_test_id(batch_id)
        with self.database.transaction() as connection:
            batch = _load_batch(connection, batch_id)
            if batch['stopped_at'] is None:
                stopped_at = _now()
                updated = connection.execute('''
                    UPDATE duels SET closed_at = ?, awaiting_ruling = 0
                    WHERE batch_id = ? AND closed_at IS NULL
                ''', (stopped_at, batch_id))
                if updated.rowcount:
                    connection.execute('UPDATE prelim_batches SET stopped_at = ? WHERE batch_id = ?',
                                       (stopped_at, batch_id))
            return _progress(connection, batch_id)

    def load_tests(self):
        with self.database.transaction(write=False) as connection:
            rows = connection.execute(f'''
                SELECT b.batch_id, b.planned_at, b.roster, {_BATCH_RULES} AS rules FROM prelim_batches b
                WHERE b.batch_id != ? AND {_BATCH_RULES} IN (?, ?) ORDER BY b.planned_at DESC, b.batch_id
            ''', (OFFICIAL_BATCH, *RULESETS))
            return {'batches': [
                {'batch_id': row['batch_id'], 'planned_at': row['planned_at'], 'rules': row['rules'],
                 'mode': 'finals' if _is_finals_roster(json.loads(row['roster'])) else 'round_robin'}
                for row in rows
            ]}

    def withdraw(self, teams):
        if not isinstance(teams, list) or not teams or any(not isinstance(team, str) for team in teams):
            raise ContestError(400, 'INVALID_WITHDRAWAL', '请选择退赛队伍')
        with self.database.transaction() as connection:
            batch = _planned_batch(connection)
            if batch['confirmed_at'] is not None:
                raise ContestError(409, 'PRELIM_CONFIRMED', '初赛赛果已确认')
            registered = {team['team_id'] for team in json.loads(batch['roster'])}
            if not set(teams) <= registered:
                raise ContestError(400, 'INVALID_WITHDRAWAL', '退赛队伍不在初赛名单中')

            timestamp = _now()
            connection.executemany('INSERT OR IGNORE INTO prelim_withdrawals VALUES (?, ?, ?)',
                                   ((OFFICIAL_BATCH, team, timestamp) for team in teams))
            withdrawn = _withdrawn_teams(connection, OFFICIAL_BATCH)
            unstarted = connection.execute('''
                SELECT d.id, d.submission FROM duels d
                WHERE d.batch_id = ? AND d.result IS NULL AND NOT EXISTS (
                    SELECT 1 FROM games g JOIN runs r ON r.game = g.id
                    WHERE g.duel = d.id AND r.submission != 'pending'
                ) ORDER BY d.id
            ''', (OFFICIAL_BATCH,))
            for row in unstarted:
                sides = json.loads(row['submission'])['sides']
                defeated = withdrawn.intersection(sides)
                if defeated:
                    result = forfeit_result(sides, FORMAL_GAMES, defeated, [])
                    save_result(connection, row['id'], dict(result, reason='退赛'))
            return _progress(connection)

    def confirm(self):
        with self.database.transaction() as connection:
            batch = _settled_batch(connection)
            if batch['confirmed_at'] is None:
                connection.execute('UPDATE prelim_batches SET confirmed_at = ? WHERE batch_id = ?',
                                   (_now(), OFFICIAL_BATCH))
            return _progress(connection)

    def standings(self):
        with self.database.transaction(write=False) as connection:
            batch = _settled_batch(connection)
            ranking, _, _ = _summarize_results(connection, batch)
            return {'rows': ranking}

    def export_results(self):
        with self.database.transaction(write=False) as connection:
            batch = _batch(connection)
            if batch is None or batch['confirmed_at'] is None:
                raise ContestError(409, 'PRELIM_NOT_CONFIRMED', '请先确认初赛赛果')
            ranking, duel_rows, effective = _summarize_results(connection, batch, include_details=True)
            sheets = (('排名', RANK_HEADERS, ranking, len(ranking)),
                      ('对决', DUEL_HEADERS, duel_rows, len(duel_rows)),
                      ('对局', GAME_HEADERS, _game_rows(connection, OFFICIAL_BATCH, effective), len(effective)))
            try:
                return write_workbook(sheets)
            except WorkbookError as error:
                raise ContestError(409, 'PRELIM_EXPORT_LIMIT', str(error)) from error
