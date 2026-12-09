"""Typed snapshots supplied to Python strategies."""
from dataclasses import dataclass, field
from functools import cached_property
from typing import Any, Optional

from engine.game import Beam as GameBeam
from engine.game import Game
from engine.maps import GameMap
from engine.rules import FINALS_RULESET, RULESET


@dataclass(frozen=True)
class InitState:
    seat: int
    max_turns: int
    map: GameMap
    finals: Optional[dict[str, Any]] = None

    @classmethod
    def from_message(cls, msg: dict) -> 'InitState':
        seat, max_turns = msg['seat'], msg['max_turns']
        if type(seat) is not int or seat not in (0, 1) or type(max_turns) is not int or max_turns < 1:
            raise ValueError('开局消息的出生点或回合上限无效')
        finals = msg.get('finals')
        return cls(seat, max_turns, GameMap.from_payload(msg['map']), finals if isinstance(finals, dict) else None)


@dataclass(frozen=True)
class Beam:
    seat: int
    x: int
    y: int
    dir: str
    speed: int
    alive: bool
    restart_in: int


@dataclass(frozen=True)
class TurnState:
    turn: int
    owner: tuple[str, ...]
    contour: tuple[str, ...]
    beams: tuple[Beam, Beam]
    score: tuple[int, int]
    lead_turns: tuple[int, int]
    time_us: tuple[int, int]
    _init: InitState = field(repr=False, compare=False)
    finals: Optional[dict[str, Any]] = None

    @classmethod
    def from_message(cls, init: InitState, msg: dict) -> 'TurnState':
        beam_fields = ('seat', 'x', 'y', 'dir', 'speed', 'alive', 'restart_in')
        finals = msg.get('finals')
        return cls(msg['turn'], tuple(msg['owner']), tuple(msg['contour']),
                   tuple(Beam(*(b[k] for k in beam_fields)) for b in msg['beams']),
                   tuple(msg['score']), tuple(msg['lead_turns']), tuple(msg['time_us']), init,
                   finals if isinstance(finals, dict) else None)

    @property
    def map(self) -> GameMap:
        return self._init.map

    @property
    def seat(self) -> int:
        return self._init.seat

    @property
    def me(self) -> Beam:
        return self.beams[self.seat]

    @property
    def enemy(self) -> Beam:
        return self.beams[1 - self.seat]

    @cached_property
    def game(self) -> Game:
        """Restore the mutable match state while sharing the original map."""
        stage = FINALS_RULESET if self.finals is not None else RULESET
        game = Game(self.map, stage=stage, max_turns=self._init.max_turns)
        game.owner = [-1 if cell == '.' else int(cell) for cell in ''.join(self.owner)]
        game.trail = [-1 if cell == '.' else int(cell) for cell in ''.join(self.contour)]
        for snapshot in self.beams:
            beam = GameBeam(snapshot.x, snapshot.y, snapshot.dir)
            beam.speed, beam.alive, beam.respawn = snapshot.speed, snapshot.alive, snapshot.restart_in
            game.beams[snapshot.seat] = beam
        game.turn = self.turn - 1
        game.lead_turns = list(self.lead_turns)
        game.time_us = list(self.time_us)
        if self.finals is not None:
            game.bonus_score = list(self.finals.get('bonus_score', [0, 0]))
            core = self.finals.get('core') or {}
            core_state = core.get('state', 'cooldown')
            game.core_state = core_state
            game.core_zone_idx = int(core.get('zone_idx', -1))
            game.core_respawn_in = int(core.get('respawn_in', 0))
            if core_state == 'held':
                game.core_holder = int(core.get('holder', -1))
                game.core_hold_left = int(core.get('hold_left', 0))
            elif core_state in ('on_ground', 'forecast'):
                pos = core.get('pos')
                if isinstance(pos, (list, tuple)) and len(pos) == 2:
                    from engine.maps import Point
                    game.core_pos = Point(int(pos[0]), int(pos[1]))
            game._prepared_turn = self.turn
            game._start_scores = [game.score(0), game.score(1)]
        return game
