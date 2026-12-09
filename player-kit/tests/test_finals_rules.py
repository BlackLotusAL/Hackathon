"""Finals ruleset boundary tests and Python SDK backward-compatibility tests."""
import json
from unittest import TestCase

from engine.game import Game
from engine.maps import generate, validate
from engine.protocol import end_message, init_message, turn_message
from engine.replay import Recorder, VerificationError, verify_replay
from engine.rules import FINALS_PARAMS, FINALS_RULESET, RULESET
from sdk.python.state import InitState, TurnState


def blank_finals_game(cells=None, *, map_id='finals-kit-test'):
    terrain = ['.' * 41] * 41
    for (x, y), tile in (cells or {}).items():
        terrain[y] = terrain[y][:x] + tile + terrain[y][x + 1:]
    return Game({
        'id': map_id, 'stage': FINALS_RULESET, 'size': 41, 'terrain': terrain,
        'calib': [[5, 5], [35, 35]], 'boost_zones': [
            {'marker': [20, 20], 'cells': [[19, 20], [20, 20], [21, 20]]},
            {'marker': [15, 25], 'cells': [[15, 25], [15, 24], [15, 26]]},
            {'marker': [25, 15], 'cells': [[25, 15], [25, 14], [25, 16]]},
        ],
    }, stage=FINALS_RULESET)


def place(game, seat, x, y, direction):
    beam = game.beams[seat]
    beam.x, beam.y, beam.dir = x, y, direction


class PlayerKitFinalsTests(TestCase):
    def test_finals_protocol_and_sdk_decoding(self):
        board = generate(88, FINALS_RULESET)
        self.assertEqual(validate(board), [])
        g = Game(board, stage=FINALS_RULESET)
        init_msg = init_message(g, 0)
        self.assertEqual(init_msg['map']['stage'], RULESET)
        init_state = InitState.from_message(init_msg)
        self.assertEqual(init_state.finals, {'params': dict(FINALS_PARAMS)})

        g.prepare_turn()
        turn_msg = turn_message(g)
        turn_state = TurnState.from_message(init_state, turn_msg)
        self.assertEqual(turn_state.finals['core']['state'], 'cooldown')
        self.assertEqual(turn_state.finals['core']['respawn_in'], 119)
        self.assertEqual(turn_state.game.stage, FINALS_RULESET)
        self.assertEqual(turn_state.game.score(0), 9)

    def test_finals_collision_bounty_and_core_steal_boundaries(self):
        # Unified collision kills both on neutral/owned ground, no bounty
        g = blank_finals_game()
        place(g, 0, 20, 20, 'R')
        place(g, 1, 23, 20, 'L')
        g.step(['R', 'L'])
        self.assertEqual((g.beams[0].alive, g.beams[1].alive), (False, False))
        self.assertEqual((g.beams[0].respawn, g.beams[1].respawn), (3, 3))
        self.assertEqual(g.bonus_score, [0, 0])

        # Trailing cut awards 4L capped at 80 and steals core preserving remaining hold_left
        g = blank_finals_game()
        g.core_state, g.core_holder, g.core_hold_left = 'held', 1, 9
        g.bonus_score[1] = 10
        for x in range(10, 32):  # 22 cells -> min(80, 88) = 80
            g.trail[g.idx(x, 12)] = 1
        place(g, 0, 15, 11, 'D')
        place(g, 1, 32, 12, 'R')
        g.step(['D', 'R'])
        self.assertEqual(g.bonus_score[0], 80)
        self.assertEqual((g.core_state, g.core_holder, g.core_hold_left), ('held', 0, 8))

    def test_finals_replay_verification(self):
        board = generate(42, FINALS_RULESET)
        g = Game(board, stage=FINALS_RULESET, core_seed=777)
        rec = Recorder(g, ['a', 'b'])
        rec.data['observations'].append({'phase': 'startup', 'startup': ['ready', 'ready'],
                                         'init': ['ok', 'ok'], 'exits': [False, False]})
        for t in range(1, g.max_turns + 1):
            g.prepare_turn()
            cmds = ['R' if t % 3 else 'D', 'L' if t % 3 else 'U']
            g.time_us[0] += 50
            g.time_us[1] += 50
            events = g.step(cmds)
            rec.record(cmds, events)
            rec.data['observations'].append({'turn': t, 'status': ['ok', 'ok'], 'us': [50, 50],
                                             'exits': [False, False]})
        rec.data['observations'].append({'phase': 'end', 'reason': g.reason, 'exits': [False, False]})
        replay = rec.finish()
        self.assertEqual(replay['core_seed'], 777)
        self.assertEqual(set(end_message(g)['finals']), {'bonus_score', 'events'})

        verified = verify_replay(replay)
        self.assertEqual(verified.turn, 600)
        self.assertEqual(verified.bonus_score, g.bonus_score)

        bad = json.loads(json.dumps(replay))
        bad['params']['restart'] = 5
        with self.assertRaises(VerificationError):
            verify_replay(bad)
