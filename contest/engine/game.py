"""Simulate turns, beam movement, and territory capture."""
from collections import deque
from functools import lru_cache
import random

from .maps import GameMap
from .rules import (DIRS, DX, DY, FINALS_PARAMS, FINALS_RULESET, OPP, PARAMS,
                    RULESET, RULESETS, compare_metrics)

__all__ = ['Beam', 'Game']


class Beam(object):
    __slots__ = ('x', 'y', 'dir', 'speed', 'alive', 'respawn')

    def __init__(self, x, y, d):
        self.x, self.y, self.dir = x, y, d
        self.speed, self.alive, self.respawn = 1, True, 0

    def copy(self):
        b = Beam(self.x, self.y, self.dir)
        b.speed, b.alive, b.respawn = self.speed, self.alive, self.respawn
        return b

    def to_dict(self, seat):
        return {'seat': seat, 'x': self.x, 'y': self.y, 'dir': self.dir, 'speed': self.speed,
                'alive': self.alive, 'restart_in': 0 if self.alive else self.respawn}


class Game(object):
    """一局对战的完整状态。

    owner[k]  : -1 无主，0/1 归属
    trail[k]  : -1 无轮廓，0/1 谁的轮廓
    time_us   : 双方累计响应时间（微秒），由裁判累加，用于单局最后一项指标比较
    """

    def __init__(self, board, stage=None, max_turns=None, core_seed=None):
        self.map = board if isinstance(board, GameMap) else GameMap.from_payload(board)
        target_stage = self.map.stage if stage is None else stage
        if target_stage not in RULESETS or self.map.stage not in RULESETS:
            raise ValueError('地图须使用当前赛题规则')
        self.stage = target_stage
        self.core_seed = core_seed
        self.owner = list(self.map.base)
        self.trail = [-1] * len(self.owner)
        self.lead_turns = [0, 0]
        self.beams = [Beam(*center, direction) for center, direction in zip(self.map.calib, ('U', 'D'))]
        self.turn = 0
        self.max_turns = max_turns or PARAMS['max_turns']
        self.done = False
        self.winner = None         # 0 / 1；未结束、双败或指标全同为 None
        self.reason = ''
        self.time_us = [0, 0]
        self.events = []

        # 决赛增量状态（初赛模式下不参与结算、不对外暴露）
        self.bonus_score = [0, 0]
        self._core_rng = (
            random.Random(f'finals-core-{core_seed}' if core_seed is not None else f'finals-core-{self.map.id}')
            if self.stage == FINALS_RULESET else None
        )
        self._core_sequence = []
        self._core_spawn_count = 0
        self.core_state = 'cooldown'
        self.core_zone_idx = -1
        self.core_pos = None
        self.core_holder = -1
        self.core_hold_left = 0
        self.core_respawn_in = FINALS_PARAMS['core_first_spawn'] - 1  # 第 1 回合为 119，第 100 回合为 20
        self._core_move_pickup_turn = -1
        self._core_cooldown_entered_turn = -1
        self._prepared_turn = -1
        self._start_scores = [9, 9]
        self._prep_finals_events = []
        self._last_settle_finals_events = []
        self._last_turn_finals_events = []

    # ------------------------------------------------------------ 基本工具
    def idx(self, x, y):
        return y * self.map.size + x

    def inb(self, x, y):
        size = self.map.size
        return 0 <= x < size and 0 <= y < size

    def val(self, k):
        return PARAMS['key_value'] if self.map.tiles[k] == '*' else 1

    def score(self, s):
        if self.stage == FINALS_RULESET:
            return territory_face(self, s) + self.bonus_score[s]
        face, edges = territory_value(self, s)
        return face - edges // 3

    def _core_zone_at(self, index):
        """Return the zone index (0/1/2) for the `index`-th core spawn (3-per-group without consecutive repeats)."""
        while len(self._core_sequence) <= index:
            bag = [0, 1, 2]
            self._core_rng.shuffle(bag)
            if self._core_sequence and bag[0] == self._core_sequence[-1]:
                bag[0], bag[1] = bag[1], bag[0]
            self._core_sequence.extend(bag)
        return self._core_sequence[index]

    def prepare_turn(self):
        """执行第 7.1 节回合准备（幂等），应在推送 turn 消息前调用。"""
        if self.done or self.stage != FINALS_RULESET:
            return []
        upcoming = self.turn + 1
        if self._prepared_turn == upcoming:
            return list(self._prep_finals_events)
        self._prepared_turn = upcoming
        self._start_scores = [self.score(0), self.score(1)]
        self._prep_finals_events = []

        if self.core_state in ('cooldown', 'forecast'):
            if self.core_respawn_in <= 0:
                zone_idx = self._core_zone_at(self._core_spawn_count)
                self._core_spawn_count += 1
                marker = self.map.boost_zones[zone_idx].marker
                self.core_state = 'on_ground'
                self.core_zone_idx = zone_idx
                self.core_pos = marker
                self.core_respawn_in = 0
                self._prep_finals_events.append({
                    't': 'core_spawn', 'turn': upcoming, 'zone_idx': zone_idx, 'pos': [marker.x, marker.y],
                })
                for s in (0, 1):
                    b = self.beams[s]
                    if b.alive and (b.x, b.y) == (marker.x, marker.y):
                        self.core_state = 'held'
                        self.core_holder = s
                        self.core_hold_left = FINALS_PARAMS['core_hold_turns']
                        self.core_zone_idx = -1
                        self.core_pos = None
                        self._core_move_pickup_turn = -1
                        self._prep_finals_events.append({
                            't': 'core_pickup', 'turn': upcoming, 's': s,
                            'zone_idx': zone_idx, 'pos': [marker.x, marker.y],
                        })
                        break
            elif self.core_respawn_in <= FINALS_PARAMS['core_forecast']:
                zone_idx = self._core_zone_at(self._core_spawn_count)
                marker = self.map.boost_zones[zone_idx].marker
                self.core_state = 'forecast'
                self.core_zone_idx = zone_idx
                self.core_pos = marker
            else:
                self.core_state = 'cooldown'
                self.core_zone_idx = -1
                self.core_pos = None
        return list(self._prep_finals_events)

    def finals_init(self):
        """Return the optional init.finals payload (§9.1)."""
        return {'params': dict(FINALS_PARAMS)}

    def finals_state(self, *, for_turn_message=False):
        """Return the optional finals state snapshot (§9.2)."""
        if self.core_state == 'held':
            holder = self.beams[self.core_holder]
            core = {
                'state': 'held',
                'zone_idx': -1,
                'pos': [holder.x, holder.y],
                'holder': self.core_holder,
                'hold_left': self.core_hold_left,
                'respawn_in': 0,
            }
        elif self.core_state == 'on_ground':
            core = {
                'state': 'on_ground',
                'zone_idx': self.core_zone_idx,
                'pos': [self.core_pos.x, self.core_pos.y],
                'holder': -1,
                'hold_left': 0,
                'respawn_in': 0,
            }
        elif self.core_state == 'forecast':
            core = {
                'state': 'forecast',
                'zone_idx': self.core_zone_idx,
                'pos': [self.core_pos.x, self.core_pos.y],
                'holder': -1,
                'hold_left': 0,
                'respawn_in': self.core_respawn_in,
            }
        else:
            core = {
                'state': 'cooldown',
                'zone_idx': -1,
                'pos': None,
                'holder': -1,
                'hold_left': 0,
                'respawn_in': self.core_respawn_in,
            }

        if for_turn_message:
            if self.turn == 0:
                events = []
            else:
                events = [dict(item) for item in self._last_settle_finals_events] + [
                    dict(item) for item in self._prep_finals_events
                ]
        else:
            events = [dict(item) for item in self._last_turn_finals_events]

        return {
            'bonus_score': list(self.bonus_score),
            'events': events,
            'core': core,
        }

    def finals_end(self):
        """Return the optional end.finals payload (§9.3)."""
        return {
            'bonus_score': list(self.bonus_score),
            'events': [dict(item) for item in self._last_turn_finals_events],
        }

    def copy(self):
        g = Game.__new__(Game)
        g.__dict__.update(self.__dict__)
        g.owner = self.owner[:]
        g.trail = self.trail[:]
        g.lead_turns = self.lead_turns[:]
        g.time_us = self.time_us[:]
        g.beams = [b.copy() for b in self.beams]
        g.events = []
        g.bonus_score = self.bonus_score[:]
        if self._core_rng is not None:
            rng = random.Random()
            rng.setstate(self._core_rng.getstate())
            g._core_rng = rng
        g._core_sequence = self._core_sequence[:]
        g._start_scores = self._start_scores[:]
        g._prep_finals_events = [dict(item) for item in self._prep_finals_events]
        g._last_settle_finals_events = [dict(item) for item in self._last_settle_finals_events]
        g._last_turn_finals_events = [dict(item) for item in self._last_turn_finals_events]
        return g

    # ------------------------------------------------------------ 结算子过程
    def fill_cells(self, s):
        """s 在当前局面下闭合会得到的候选格：自己的全部轮廓格 + 被围住的格（不含基板缺陷和敌方校准区）。"""
        N = self.map.size
        NN = N * N
        owner, trail, terrain, base = self.owner, self.trail, self.map.tiles, self.map.base
        wall = [owner[k] == s or trail[k] == s for k in range(NN)]
        seen = [False] * NN
        st = []
        for k in range(NN):
            x, y = k % N, k // N
            if (x == 0 or y == 0 or x == N - 1 or y == N - 1) and not wall[k]:
                seen[k] = True
                st.append(k)
        adjacent = _neighbors(N)
        while st:
            for nk in adjacent[st.pop()]:
                if not seen[nk] and not wall[nk]:
                    seen[nk] = True
                    st.append(nk)
        return [k for k in range(NN) if owner[k] != s and base[k] < 0 and terrain[k] != '#'
                and (trail[k] == s or not seen[k])]

    def step(self, cmds):
        """按当前赛段规则执行一回合。"""
        if self.done:
            return []
        ev = []
        if self.stage == FINALS_RULESET:
            if self._prepared_turn != self.turn + 1:
                self.prepare_turn()
            self.turn += 1
            _step_finals(self, cmds, ev)
        else:
            self.turn += 1
            _move_beams(self, cmds, ev)
        scores = [self.score(s) for s in (0, 1)]
        if scores[0] != scores[1]:
            self.lead_turns[int(scores[1] > scores[0])] += 1
        # 胜负
        if self.turn >= self.max_turns:
            self.done = True
            self.winner, self.reason = self.decide()
            ev.append({'t': 'end', 's': self.winner, 'reason': self.reason})
        self.events = ev
        return ev

    def metrics(self):
        return {'score': [self.score(0), self.score(1)],
                'lead_turns': list(self.lead_turns), 'time_us': list(self.time_us)}

    def decide(self):
        """返回胜方出生点编号和胜负原因。"""
        winner, metric = compare_metrics(self.metrics())
        reason = {'score': 'limit', 'time_us': 'time', None: 'tie'}.get(metric, metric)
        return winner, reason

    def forfeit(self, loser, reason):
        """loser 为 -1 表示本局双败。"""
        self.done = True
        self.reason = 'double_loss' if loser == -1 else reason
        self.winner = None if loser == -1 else 1 - loser
        self.events = [{'t': 'end', 's': self.winner, 'reason': self.reason}]


@lru_cache(maxsize=8)
def _neighbors(size):
    return tuple(tuple(ny * size + nx for nx, ny in
                       ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1))
                       if 0 <= nx < size and 0 <= ny < size)
                 for y in range(size) for x in range(size))


def territory_face(game, side):
    """Return the weighted territory face sum for one seat (no perimeter cost)."""
    return sum(game.val(k) for k, seat in enumerate(game.owner) if seat == side)


def territory_value(game, side):
    """Return the weighted area and exposed edge count for one seat."""
    face = edges = 0
    owner = game.owner
    adjacent = _neighbors(game.map.size)
    base = game.map.base
    for k, seat in enumerate(owner):
        if seat == side:
            face += game.val(k)
            if base[k] != side:
                edges += 4 - sum(owner[n] == side for n in adjacent[k])
    return face, edges


# ---------------------------------------------------------------- 初赛结算
def _move_beams(game, cmds, ev):
    cut = [False, False]
    mv = [0, 0]
    # 第 1 步 确定方向，以及走 1 格还是 2 格
    for s in (0, 1):
        b = game.beams[s]
        if not b.alive:
            continue
        command = cmds[s]
        if command in DIRS and command != OPP[b.dir]:
            b.dir = command
        b.speed = mv[s] = game.map.move_steps(b.x, b.y)
    for sub in (1, 2):
        movers = [s for s in (0, 1) if game.beams[s].alive and not cut[s] and mv[s] >= sub]
        if movers:
            _move_one_step(game, movers, cut, ev)
    # 第 7 步 报废与补标
    restart_cut = [False, False]
    for s in (0, 1):
        if cut[s]:
            _down_beam(game, s, ev)
    for s in (0, 1):
        b = game.beams[s]
        if b.alive or cut[s]:
            continue
        b.respawn -= 1
        if b.respawn > 0:
            continue
        cx, cy = game.map.calib[s]
        b.alive, b.x, b.y, b.dir, b.speed, b.respawn = True, cx, cy, ('U' if s == 0 else 'D'), 1, 0
        if game.trail[game.idx(cx, cy)] == 1 - s:      # 重新启动视为移入该格
            restart_cut[1 - s] = True
        ev.append({'t': 'respawn', 's': s})
    for s in (0, 1):
        if restart_cut[s] and game.beams[s].alive:
            _down_beam(game, s, ev)
    for s in (0, 1):                                    # 补标轮廓
        b = game.beams[s]
        if not b.alive:
            continue
        k = game.idx(b.x, b.y)
        if game.owner[k] != s and game.trail[k] != s:
            game.trail[k] = s


def _down_beam(game, seat, events, restart_turns=None):
    for k, trail_seat in enumerate(game.trail):
        if trail_seat == seat:
            game.trail[k] = -1
    beam = game.beams[seat]
    beam.alive = False
    beam.respawn = PARAMS['restart'] if restart_turns is None else restart_turns
    beam.speed = 1
    events.append({'t': 'down', 's': seat})


def _move_one_step(game, movers, cut, ev):
    """一个移动步（第 2～6 步）。movers 为本移动步移动的座位。"""
    start_trail = game.trail[:]
    tx, ty = [0, 0], [0, 0]
    moving = [False, False]
    # 第 2 步 撞缺陷与出界
    for s in movers:
        b = game.beams[s]
        tx[s], ty[s] = b.x + DX[b.dir], b.y + DY[b.dir]
        moving[s] = True
        in_bounds = game.inb(tx[s], ty[s])
        if not in_bounds or game.map.tiles[game.idx(tx[s], ty[s])] == '#':
            cut[s] = True
            moving[s] = False
            ev.append({'t': 'crash', 's': s})
    # 第 3 步 束斑碰撞
    if moving[0] and moving[1]:
        a, b = game.beams
        same = tx[0] == tx[1] and ty[0] == ty[1]
        swap = tx[0] == b.x and ty[0] == b.y and tx[1] == a.x and ty[1] == a.y
        if same or swap:
            for s in (0, 1):
                if game.owner[game.idx(tx[s], ty[s])] != s:
                    cut[s] = True
                    moving[s] = False
            ev.append({'t': 'collide'})
    # 第 4 步 移动
    for s in (0, 1):
        if moving[s]:
            game.beams[s].x, game.beams[s].y = tx[s], ty[s]
    # 第 5 步 扫过轮廓（按本移动步开始时的轮廓判断）
    for s in (0, 1):
        if not moving[s]:
            continue
        k = game.idx(game.beams[s].x, game.beams[s].y)
        tr = start_trail[k]
        if tr == s:
            cut[s] = True
            ev.append({'t': 'selfcut', 's': s})
        elif tr == 1 - s:
            cut[1 - s] = True
            ev.append({'t': 'cut', 's': s})
    _extend_and_close(game, moving, cut, ev)


def _extend_and_close(game, moving, cut, events):
    closers = []
    for seat, beam in enumerate(game.beams):
        if moving[seat] and not cut[seat]:
            k = game.idx(beam.x, beam.y)
            if game.owner[k] != seat:
                game.trail[k] = seat
            elif seat in game.trail:
                closers.append(seat)

    claims = {s: set(game.fill_cells(s)) for s in closers}
    shared = claims[0] & claims[1] if len(closers) == 2 else set()
    for s in closers:
        captured = claims[s] - shared
        for k in captured:
            game.owner[k] = s
        events.append({'t': 'close', 's': s, 'gain': sum(game.val(k) for k in captured)})
    if closers:
        for k, s in enumerate(game.trail):
            if s in claims:
                game.trail[k] = -1


# ---------------------------------------------------------------- 决赛结算
def _filter_enclosed_unowned_holes(game, seat, candidates):
    """§7.2.4 闭合第 3 步：仅以己方已有图形区为阻挡扩散出的无主空洞片，须含本方轮廓格才可划入。"""
    if not candidates:
        return candidates
    N = game.map.size
    NN = N * N
    owner, trail, terrain, base = game.owner, game.trail, game.map.tiles, game.map.base
    seen_owner = [False] * NN
    st = []
    for k in range(NN):
        x, y = k % N, k // N
        if (x == 0 or y == 0 or x == N - 1 or y == N - 1) and owner[k] != seat:
            seen_owner[k] = True
            st.append(k)
    adjacent = _neighbors(N)
    while st:
        for nk in adjacent[st.pop()]:
            if not seen_owner[nk] and owner[nk] != seat:
                seen_owner[nk] = True
                st.append(nk)

    enclosed_unowned = {
        k for k in range(NN)
        if not seen_owner[k] and owner[k] == -1 and base[k] < 0 and terrain[k] != '#'
    }
    if not (enclosed_unowned & candidates):
        return candidates

    visited = set()
    excluded = set()
    for start in enclosed_unowned:
        if start in visited:
            continue
        comp = []
        has_own_trail = False
        q = deque([start])
        visited.add(start)
        while q:
            cur = q.popleft()
            comp.append(cur)
            if trail[cur] == seat:
                has_own_trail = True
            for nk in adjacent[cur]:
                if nk in enclosed_unowned and nk not in visited:
                    visited.add(nk)
                    q.append(nk)
        if not has_own_trail:
            excluded.update(comp)
    return candidates - excluded


def _enter_core_cooldown(game, settle_events, ev, event_type, holder, *, reason=None):
    game.core_state = 'cooldown'
    game.core_zone_idx = -1
    game.core_pos = None
    game.core_holder = -1
    game.core_hold_left = 0
    game.core_respawn_in = FINALS_PARAMS['core_cooldown']
    game._core_move_pickup_turn = -1
    game._core_cooldown_entered_turn = game.turn
    entry = {'t': event_type, 'turn': game.turn, 'holder': holder}
    if reason is not None:
        entry['reason'] = reason
    settle_events.append(entry)
    ev.append(entry)


def _step_finals(game, cmds, ev):
    """按《决赛赛题规则》第 7 章执行单回合结算。"""
    start_scores = list(game._start_scores)
    prep_events = list(game._prep_finals_events)
    game._prep_finals_events = []
    game._prepared_turn = -1
    ev.extend(prep_events)
    settle_events = []

    # 7.1.3 确定方向和步数（加速区起步或持有超频晶核走 2 格，不叠加）
    cut = [False, False]
    cut_reason = [None, None]
    cut_by = [None, None]
    cut_trail_len = [0, 0]
    mv = [0, 0]
    for s in (0, 1):
        b = game.beams[s]
        if not b.alive:
            continue
        command = cmds[s]
        if command in DIRS and command != OPP[b.dir]:
            b.dir = command
        has_boost = (game.map.move_steps(b.x, b.y) == 2
                     or (game.core_state == 'held' and game.core_holder == s))
        b.speed = mv[s] = 2 if has_boost else 1

    # 7.2 移动结算
    for sub in (1, 2):
        movers = [s for s in (0, 1) if game.beams[s].alive and not cut[s] and mv[s] >= sub]
        if movers:
            _move_one_step_finals(game, movers, cut, cut_reason, cut_by, cut_trail_len, settle_events, ev)

    # 7.3.1 移动步报废处理：赏金（仅截断方本回合存活）、晶核易主/消散、离场清轮廓
    for s in (0, 1):
        if cut[s] and cut_reason[s] == 'cut' and cut_by[s] is not None:
            killer = cut_by[s]
            if game.beams[killer].alive and not cut[killer]:
                delta = max(0, start_scores[s] - start_scores[killer])
                trail_len = cut_trail_len[s]
                mult = FINALS_PARAMS['bounty_comeback_mult'] if delta > 0 else 1
                total = min(
                    FINALS_PARAMS['bounty_base_cap'] * mult,
                    FINALS_PARAMS['bounty_per_cell'] * mult * trail_len,
                )
                if total > 0:
                    game.bonus_score[killer] += total
                    entry = {
                        't': 'bounty', 'turn': game.turn, 's': killer, 'victim': s,
                        'trail': trail_len, 'comeback': delta > 0, 'total': total,
                    }
                    settle_events.append(entry)
                    ev.append(entry)

    if game.core_state == 'held' and cut[game.core_holder]:
        holder = game.core_holder
        killer = cut_by[holder]
        if (cut_reason[holder] == 'cut' and killer is not None
                and not cut[killer] and game.beams[killer].alive):
            # 易主沿用剩余时长，易主不限次数
            game.core_holder = killer
            entry = {'t': 'core_steal', 'turn': game.turn, 's': killer, 'from': holder}
            settle_events.append(entry)
            ev.append(entry)
        else:
            _enter_core_cooldown(game, settle_events, ev, 'core_dissipate', holder,
                                 reason=cut_reason[holder] or 'down')

    restart_turns = FINALS_PARAMS['restart_turns']
    for s in (0, 1):
        if cut[s]:
            _down_beam(game, s, ev, restart_turns=restart_turns)

    # 7.3.2 安全重启（第 3 个停机回合末重启；出生点仅有对手轮廓时保留对手全部轮廓）
    for s in (0, 1):
        b = game.beams[s]
        if b.alive or cut[s]:
            continue
        b.respawn -= 1
        if b.respawn > 0:
            continue
        cx, cy = game.map.calib[s]
        other = 1 - s
        ob = game.beams[other]
        if ob.alive and (ob.x, ob.y) == (cx, cy):
            if game.core_state == 'held' and game.core_holder == other:
                _enter_core_cooldown(game, settle_events, ev, 'core_dissipate', other, reason='respawn')
            ev.append({'t': 'collide'})
            _down_beam(game, other, ev, restart_turns=restart_turns)
        b.alive, b.x, b.y, b.dir, b.speed, b.respawn = True, cx, cy, ('U' if s == 0 else 'D'), 1, 0
        ev.append({'t': 'respawn', 's': s})

    # 7.4.1 计时器更新
    if game.core_state == 'held':
        if game._core_move_pickup_turn != game.turn:
            game.core_hold_left -= 1
            if game.core_hold_left <= 0:
                _enter_core_cooldown(game, settle_events, ev, 'core_overload', game.core_holder)
    elif game.core_state in ('cooldown', 'forecast'):
        if game._core_cooldown_entered_turn != game.turn:
            game.core_respawn_in -= 1

    game._last_settle_finals_events = settle_events
    game._last_turn_finals_events = prep_events + settle_events


def _move_one_step_finals(game, movers, cut, cut_reason, cut_by, cut_trail_len, settle_events, ev):
    """§7.2 决赛单个移动步（1. 撞墙 → 2. 碰撞 → 3. 移动与截断 → 4. 拾取/延伸/闭合/补标）。"""
    start_trail = game.trail[:]
    tx, ty = [0, 0], [0, 0]
    moving = [False, False]

    # 1. 撞缺陷与出界
    for s in movers:
        b = game.beams[s]
        tx[s], ty[s] = b.x + DX[b.dir], b.y + DY[b.dir]
        moving[s] = True
        in_bounds = game.inb(tx[s], ty[s])
        if not in_bounds or game.map.tiles[game.idx(tx[s], ty[s])] == '#':
            cut[s] = True
            cut_reason[s] = 'crash'
            moving[s] = False
            ev.append({'t': 'crash', 's': s})

    # 2. 束斑碰撞（先于踩线；己方校准区内免死）
    if moving[0] and moving[1]:
        a, b = game.beams
        same = tx[0] == tx[1] and ty[0] == ty[1]
        swap = tx[0] == b.x and ty[0] == b.y and tx[1] == a.x and ty[1] == a.y
        if same or swap:
            for s in (0, 1):
                if game.map.base[game.idx(tx[s], ty[s])] != s:
                    cut[s] = True
                    cut_reason[s] = 'collide'
                    moving[s] = False
            ev.append({'t': 'collide'})
    else:
        for s in (0, 1):
            if not moving[s]:
                continue
            other = 1 - s
            ob = game.beams[other]
            if ob.alive and not cut[other] and (tx[s], ty[s]) == (ob.x, ob.y):
                base_owner = game.map.base[game.idx(tx[s], ty[s])]
                if base_owner != s:
                    cut[s] = True
                    cut_reason[s] = 'collide'
                    moving[s] = False
                if base_owner != other:
                    cut[other] = True
                    cut_reason[other] = 'collide'
                ev.append({'t': 'collide'})

    # 3. 移动与截断（按本步开始轮廓检查存活方轮廓；同时自断与被截断记为被截断）
    alive_at_step3 = [game.beams[s].alive and not cut[s] for s in (0, 1)]
    for s in (0, 1):
        if moving[s]:
            game.beams[s].x, game.beams[s].y = tx[s], ty[s]

    step_selfcut = [False, False]
    step_cut_by = [None, None]
    step_cut_len = [0, 0]
    for s in (0, 1):
        if not moving[s]:
            continue
        tr = start_trail[game.idx(game.beams[s].x, game.beams[s].y)]
        if tr == s and alive_at_step3[s]:
            step_selfcut[s] = True
        elif tr == 1 - s and alive_at_step3[1 - s]:
            step_cut_by[1 - s] = s
            step_cut_len[1 - s] = sum(1 for cell in start_trail if cell == 1 - s)

    for s in (0, 1):
        if step_cut_by[s] is not None:
            cut[s] = True
            cut_reason[s] = 'cut'
            cut_by[s] = step_cut_by[s]
            cut_trail_len[s] = step_cut_len[s]
            ev.append({'t': 'cut', 's': step_cut_by[s]})
        elif step_selfcut[s]:
            cut[s] = True
            cut_reason[s] = 'selfcut'
            ev.append({'t': 'selfcut', 's': s})

    # 4. 拾取、延伸、闭合与步内补标
    for s in (0, 1):
        if not (moving[s] and not cut[s]):
            continue
        if game.core_state == 'on_ground' and (game.beams[s].x, game.beams[s].y) == (game.core_pos.x, game.core_pos.y):
            zone_idx = game.core_zone_idx
            pos = [game.core_pos.x, game.core_pos.y]
            game.core_state = 'held'
            game.core_holder = s
            game.core_hold_left = FINALS_PARAMS['core_hold_turns']
            game.core_zone_idx = -1
            game.core_pos = None
            game._core_move_pickup_turn = game.turn
            entry = {'t': 'core_pickup', 'turn': game.turn, 's': s, 'zone_idx': zone_idx, 'pos': pos}
            settle_events.append(entry)
            ev.append(entry)

    closers = []
    for seat, beam in enumerate(game.beams):
        if moving[seat] and not cut[seat]:
            k = game.idx(beam.x, beam.y)
            if game.owner[k] != seat:
                game.trail[k] = seat
            elif seat in game.trail:
                closers.append(seat)

    if closers:
        claims = {s: set(game.fill_cells(s)) for s in closers}
        shared = claims[0] & claims[1] if len(closers) == 2 else set()
        filtered = {s: _filter_enclosed_unowned_holes(game, s, claims[s] - shared) for s in closers}
        for s in closers:
            captured = filtered[s]
            for k in captured:
                game.owner[k] = s
            gain = sum(game.val(k) for k in captured)
            ev.append({'t': 'close', 's': s, 'gain': gain})
            if game.core_state == 'held' and game.core_holder == s and gain > 0:
                extra = (gain * 3) // 10
                if extra > 0:
                    game.bonus_score[s] += extra
                    ev.append({'t': 'core_bonus', 's': s, 'bonus': extra})
        for k, s in enumerate(game.trail):
            if s in claims:
                game.trail[k] = -1

    # 补标：闭合清轮廓后，在场存活束斑所在格若在己方图形区外且无己方轮廓，立即补标己方轮廓
    for s in (0, 1):
        b = game.beams[s]
        if b.alive and not cut[s]:
            k = game.idx(b.x, b.y)
            if game.owner[k] != s and game.trail[k] != s:
                game.trail[k] = s
