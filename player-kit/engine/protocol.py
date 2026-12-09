"""Encode the version 1 Bot messages and parse turn replies."""
import json
import re

from .rules import FINALS_RULESET, RULESET, valid_command

MAX_REQUEST_BYTES = 65536
MAX_RESPONSE_BYTES = 16384
RUN_ID = re.compile(r'run-[0-9]+\.[1-9][0-9]*')


def json_object(body):
    def bad_constant(value):
        raise ValueError('invalid JSON constant: ' + value)

    obj = json.loads(body.decode('utf-8'), parse_constant=bad_constant)
    if not isinstance(obj, dict):
        raise ValueError('expected a JSON object')
    return obj


def init_message(game, seat):
    wire_stage = RULESET if game.stage == FINALS_RULESET else None
    msg = {
        'type': 'init', 'seat': seat, 'max_turns': game.max_turns,
        'map': game.map.to_payload(wire_stage=wire_stage),
    }
    if game.stage == FINALS_RULESET:
        msg['finals'] = game.finals_init()
    return msg


def grid_rows(game):
    """owner / contour 两张网格，每行一个字符串。"""
    N = game.map.size
    own, con = [], []
    for y in range(N):
        o, c = [], []
        for x in range(N):
            k = y * N + x
            w = game.owner[k]
            o.append('.' if w < 0 else str(w))
            t = game.trail[k]
            c.append('.' if t < 0 else str(t))
        own.append(''.join(o)); con.append(''.join(c))
    return own, con


def board_status(game, *, for_turn_message=False):
    status = {
        'beams': [b.to_dict(s) for s, b in enumerate(game.beams)],
        **game.metrics(),
    }
    if game.stage == FINALS_RULESET:
        status['finals'] = game.finals_state(for_turn_message=for_turn_message)
    return status


def turn_message(game):
    own, con = grid_rows(game)
    return {'type': 'turn', 'turn': game.turn + 1, 'owner': own, 'contour': con,
            **board_status(game, for_turn_message=True)}


def end_message(game):
    msg = {'type': 'end', 'turn': game.turn, 'winner': game.winner, 'reason': game.reason,
           **game.metrics()}
    if game.stage == FINALS_RULESET:
        msg['finals'] = game.finals_end()
    return msg


def dumps(msg):
    return json.dumps(msg, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def parse_reply(body):
    """解析回合回复（str 或 bytes）。返回 (turn, cmd)；格式不对返回 None。cmd 只接受 U/D/L/R。"""
    try:
        obj = json_object(body.encode('utf-8') if isinstance(body, str) else body)
    except (ValueError, TypeError, AttributeError, RecursionError):
        return None
    t, cmd = obj.get('turn'), obj.get('cmd')
    if type(t) is not int or not valid_command(cmd):
        return None
    return t, cmd
