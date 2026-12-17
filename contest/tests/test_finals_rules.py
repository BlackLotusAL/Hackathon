"""Finals ruleset mechanics, boundary cases, protocol compatibility, and replay verification."""
from copy import deepcopy
import json
from unittest import TestCase

from engine import VERSION
from engine.game import Game
from engine.maps import generate, validate
from engine.protocol import end_message, init_message, json_object, turn_message
from engine.replay import Recorder, VerificationError, verify_replay
from engine.rules import FINALS_PARAMS, FINALS_RULESET, RULESET
from service.arena import ContestWorker, review_archive
from service.config import Settings
from service.duels import load_pools
from service.server import Contest
from .helpers import (ArenaStub, Bot, HttpClient, MatchFixture, TEAMS, admin_headers, case,
                      contest_handler, http_bots, run_module, sealed_maps, write_judge_task)


def blank_finals_game(cells=None, *, map_id='finals-test', boost_zones=None, core_seed=None):
    terrain = ['.' * 41] * 41
    for (x, y), tile in (cells or {}).items():
        terrain[y] = terrain[y][:x] + tile + terrain[y][x + 1:]
    zones = boost_zones or [
        {'marker': [20, 20], 'cells': [[19, 20], [20, 20], [21, 20]]},
        {'marker': [15, 25], 'cells': [[15, 25], [15, 24], [15, 26]]},
        {'marker': [25, 15], 'cells': [[25, 15], [25, 14], [25, 16]]},
    ]
    return Game({
        'id': map_id, 'stage': FINALS_RULESET, 'size': 41, 'terrain': terrain,
        'calib': [[5, 5], [35, 35]], 'boost_zones': zones,
    }, stage=FINALS_RULESET, core_seed=core_seed)


def place(game, seat, x, y, direction):
    beam = game.beams[seat]
    beam.x, beam.y, beam.dir = x, y, direction


class FinalsRulesTests(TestCase):
    @case('L0-060', '决赛无露边计分与加速区并集中心对称校验')
    def test_finals_scoring_and_boost_symmetry(self):
        g = blank_finals_game({(10, 10): '*'})
        for x in (0, 2, 4, 6):
            g.owner[g.idx(x, 0)] = 0
        g.owner[g.idx(10, 10)] = 0
        self.assertEqual(g.score(0), 16)
        g.bonus_score[0] += 35
        self.assertEqual(g.score(0), 51)
        g.owner[g.idx(10, 10)] = 1
        self.assertEqual(g.score(0), 48)

        # Generated finals maps always pass boost-union symmetry validation
        for seed in (42, 77, 101):
            board = generate(seed, FINALS_RULESET)
            self.assertEqual(validate(board), [])
        # Breaking boost-zone union symmetry must fail finals map validation
        broken = deepcopy(generate(42, FINALS_RULESET))
        broken['boost_zones'][0]['cells'].append([10, 10])
        self.assertTrue(any('并集' in err for err in validate(broken)))

    @case('L0-061', '决赛统一碰撞：同格、互换、踏入停步对手一律双毁，仅校准区免死且先于踩线无赏金')
    def test_finals_unified_collision(self):
        # 1. Same target cell inside seat 0's normal territory -> BOTH die, no bounty
        g = blank_finals_game()
        place(g, 0, 10, 10, 'R')
        place(g, 1, 12, 10, 'L')
        g.owner[g.idx(11, 10)] = 0
        events = g.step(['R', 'L'])
        self.assertIn({'t': 'collide'}, events)
        self.assertEqual((g.beams[0].alive, g.beams[1].alive), (False, False))
        self.assertEqual(g.bonus_score, [0, 0])

        # 2. Same target cell inside seat 0's 3x3 calib -> seat 0 survives, seat 1 dies, no bounty
        g = blank_finals_game()
        place(g, 0, 5, 5, 'R')
        place(g, 1, 7, 5, 'L')
        events = g.step(['R', 'L'])
        self.assertIn({'t': 'collide'}, events)
        self.assertEqual((g.beams[0].alive, g.beams[1].alive), (True, False))
        self.assertEqual((g.beams[0].x, g.beams[0].y), (6, 5))
        self.assertEqual(g.bonus_score, [0, 0])

        # 3. Head-on swap on owned territory -> BOTH die, no bounty
        g = blank_finals_game()
        place(g, 0, 10, 10, 'R')
        place(g, 1, 11, 10, 'L')
        g.owner[g.idx(10, 10)], g.owner[g.idx(11, 10)] = 1, 0
        events = g.step(['R', 'L'])
        self.assertIn({'t': 'collide'}, events)
        self.assertEqual((g.beams[0].alive, g.beams[1].alive), (False, False))
        self.assertEqual(g.bonus_score, [0, 0])

        # 4. 2-step beam stepping onto 1-step beam that finished step 1 -> collision, BOTH die
        g = blank_finals_game()
        place(g, 0, 20, 20, 'R')
        place(g, 1, 23, 20, 'L')
        g.owner[g.idx(22, 20)] = 1
        events = g.step(['R', 'L'])
        self.assertIn({'t': 'collide'}, events)
        self.assertEqual((g.beams[0].alive, g.beams[1].alive), (False, False))
        self.assertEqual(g.bonus_score, [0, 0])

        # 5. 2-step beam stepping onto 1-step beam resting in seat 1's calib -> seat 1 survives, seat 0 dies
        g = blank_finals_game()
        g.core_state, g.core_holder, g.core_hold_left = 'held', 0, 20
        place(g, 0, 32, 35, 'R')
        place(g, 1, 35, 35, 'L')
        events = g.step(['R', 'L'])
        self.assertIn({'t': 'collide'}, events)
        self.assertEqual((g.beams[0].alive, g.beams[1].alive), (False, True))
        self.assertEqual(g.core_state, 'cooldown')
        self.assertTrue(any(e['t'] == 'core_dissipate' for e in events))

    @case('L0-062', '决赛 3 回合安全重启：出生点仅有对手轮廓时保留对手全部轮廓，占点对手按重启碰撞消散晶核')
    def test_finals_three_turn_safe_respawn(self):
        # Case A: Enemy trail on spawn cell is PRESERVED, enemy stays alive, no bounty
        g = blank_finals_game()
        place(g, 0, 0, 0, 'L')
        g.step(['L', 'D'])
        self.assertEqual((g.beams[0].alive, g.beams[0].respawn), (False, 3))
        place(g, 1, 8, 5, 'R')
        g.trail[g.idx(5, 5)] = 1
        g.trail[g.idx(6, 5)] = 1
        g.step(['U', 'R'])
        g.step(['U', 'R'])
        g.step(['U', 'R'])
        self.assertTrue(g.beams[0].alive)
        self.assertEqual((g.beams[0].x, g.beams[0].y, g.beams[0].dir), (5, 5, 'U'))
        self.assertTrue(g.beams[1].alive)
        self.assertEqual(g.trail[g.idx(5, 5)], 1)  # preserved!
        self.assertEqual(g.trail[g.idx(6, 5)], 1)
        self.assertEqual(g.bonus_score, [0, 0])

        # Case B: Enemy beam occupies spawn cell on respawn -> enemy dies, core_dissipate, no bounty/steal
        g = blank_finals_game()
        place(g, 0, 0, 0, 'L')
        g.step(['L', 'D'])
        g.core_state, g.core_holder, g.core_hold_left = 'held', 1, 30
        g.step(['U', 'D'])
        g.step(['U', 'D'])
        place(g, 1, 3, 5, 'R')
        events = g.step(['U', 'R'])
        self.assertTrue(g.beams[0].alive)
        self.assertFalse(g.beams[1].alive)
        self.assertEqual(g.bonus_score, [0, 0])
        self.assertEqual(g.core_state, 'cooldown')
        self.assertTrue(any(e['t'] == 'core_dissipate' and e.get('reason') == 'respawn' for e in events))

    @case('L0-063', '动态终结赏金：普通 2L(≤40)、逆风 4L(≤80)、互断均不得分、同时自断与被断记被断')
    def test_finals_dynamic_bounty_and_cut_priority(self):
        # 1. Normal cut (delta == 0): L=1 -> 2 (no floor!), L=25 -> capped at 40
        g = blank_finals_game()
        g.trail[g.idx(15, 12)] = 1
        place(g, 0, 15, 11, 'D')
        place(g, 1, 20, 20, 'R')
        g.step(['D', 'R'])
        self.assertEqual(g.bonus_score[0], 2)

        g = blank_finals_game()
        for x in range(10, 35):  # 25 cells
            g.trail[g.idx(x, 12)] = 1
        place(g, 0, 15, 11, 'D')
        place(g, 1, 35, 12, 'R')
        g.step(['D', 'R'])
        self.assertEqual(g.bonus_score[0], 40)

        # 2. Comeback cut (delta > 0, even 1 point behind): L=15 -> 60, L=25 -> capped at 80
        g = blank_finals_game()
        g.bonus_score[1] = 1
        for x in range(10, 25):  # 15 cells
            g.trail[g.idx(x, 12)] = 1
        place(g, 0, 15, 11, 'D')
        place(g, 1, 25, 12, 'R')
        g.step(['D', 'R'])
        self.assertEqual(g.bonus_score[0], 60)

        g = blank_finals_game()
        g.bonus_score[1] = 5
        for x in range(10, 35):  # 25 cells
            g.trail[g.idx(x, 12)] = 1
        place(g, 0, 15, 11, 'D')
        place(g, 1, 35, 12, 'R')
        g.step(['D', 'R'])
        self.assertEqual(g.bonus_score[0], 80)

        # 3. Mutual cut in same turn -> NEITHER side survives -> ZERO bounty for BOTH!
        g = blank_finals_game()
        g.bonus_score[1] = 80
        g.trail[g.idx(10, 11)] = 1
        for x in range(20, 26):
            g.trail[g.idx(x, 21)] = 0
        place(g, 0, 10, 10, 'D')
        place(g, 1, 22, 20, 'D')
        g.step(['D', 'D'])
        self.assertEqual((g.beams[0].alive, g.beams[1].alive), (False, False))
        self.assertEqual(g.bonus_score, [0, 80])

        # 4. Simultaneous selfcut + cut by surviving opponent -> recorded as cut -> opponent gets bounty & steals core
        g = blank_finals_game()
        g.core_state, g.core_holder, g.core_hold_left = 'held', 1, 25
        for x in range(10, 15):  # 5 cells
            g.trail[g.idx(x, 12)] = 1
        g.trail[g.idx(15, 11)] = 1  # 6th cell -> seat 1 moves U into own trail while seat 0 moves D onto (12, 12)
        place(g, 0, 12, 11, 'D')
        place(g, 1, 15, 12, 'U')
        events = g.step(['D', 'U'])
        self.assertEqual((g.beams[0].alive, g.beams[1].alive), (True, False))
        self.assertEqual(g.bonus_score[0], 12)  # 2 * 6
        self.assertEqual((g.core_state, g.core_holder, g.core_hold_left), ('held', 0, 24))
        self.assertTrue(any(e['t'] == 'core_steal' and e['s'] == 0 for e in events))

    @case('L0-064', '闭合无主空洞分片校验与步内补标（第 1 步被抢脚下地后立即可被第 2 步截断）')
    def test_finals_closure_hole_component_and_substep_patch(self):
        # 1. Pre-existing donut hole of unowned cells inside seat 0 territory:
        # closing a separate loop elsewhere must NOT capture the unowned hole!
        g = blank_finals_game()
        for y in range(10, 15):
            for x in range(10, 15):
                if not (11 <= x <= 13 and 11 <= y <= 13):
                    g.owner[g.idx(x, y)] = 0
        # Draw a small separate loop next to seat 0 calib (5,5): (7,5),(7,6),(6,6)
        g.trail[g.idx(7, 5)] = 0
        g.trail[g.idx(7, 6)] = 0
        place(g, 0, 7, 6, 'L')  # steps into own calib (6, 6) -> closes
        place(g, 1, 35, 35, 'D')
        g.step(['L', 'D'])
        # The separate loop captured (7,5) and (7,6), but donut interior (12,12) stays unowned!
        self.assertEqual(g.owner[g.idx(7, 5)], 0)
        self.assertEqual(g.owner[g.idx(12, 12)], -1)

        # 2. Now draw a single trail cell INSIDE the donut hole and return to the donut rim -> hole IS captured!
        g.trail[g.idx(11, 11)] = 0
        place(g, 0, 11, 11, 'L')  # steps into rim (10, 11)
        g.step(['L', 'D'])
        for y in range(11, 14):
            for x in range(11, 14):
                self.assertEqual(g.owner[g.idx(x, y)], 0)

        # 3. Per-substep patch: in substep 1, seat 0 closes territory under seat 1's feet (who was in own territory);
        # seat 1 immediately gets patched trail at end of substep 1 so seat 0's substep 2 cuts seat 1!
        g = blank_finals_game()
        # Seat 0 has boost (2 steps) starting at (19, 20), closes box covering (21, 20) in step 1 -> lands (20, 20),
        # then steps into (21, 20) in step 2!
        g.owner[g.idx(20, 20)] = 0
        g.owner[g.idx(21, 20)] = 1  # seat 1's territory, seat 1 stands at (21, 20) and moves D to (21, 21) -> wait:
        # Better: seat 1 stands at (21, 20) owned by seat 1, moves 1 step to (21, 20)? No, seat 1 moves 1 step to (21, 20)
        # from (21, 19) owned by seat 1 -> lands on (21, 20) in substep 1 (owned by 1 -> no trail yet),
        # while seat 0 closes over (21, 20) in substep 1! Then at end of substep 1, seat 1 is outside own territory
        # at (21, 20) -> IMMEDIATELY gets patched trail[21,20] = 1!
        # Wait: in substep 2, seat 0 moving into (21, 20) would collide with seat 1 standing there.
        # Instead check that at end of substep 1 (via seat 0 moving R then U, or checking trail after 1-step turn),
        # let's test BOTH: seat 1 moves to (22, 20) in substep 2 (with speed 2) after getting patched at (21, 20),
        # leaving trail at (21, 20) that seat 0 cuts in substep 2!
        g = blank_finals_game()
        # Make a ring of seat 0 around (21, 20): x in 20..22, y in 19..21 except (21, 20)
        for x, y in ((20, 19), (21, 19), (22, 19), (22, 20), (22, 21), (21, 21), (20, 21)):
            g.trail[g.idx(x, y)] = 0
        g.owner[g.idx(20, 20)] = 0
        g.owner[g.idx(21, 20)] = 1
        g.owner[g.idx(21, 22)] = 1  # seat 1 starts at (21, 20) -> wait: put seat 1 at (21, 18) with boost?
        # Even simpler: seat 1 starts at (21, 19) with speed=2 (core holder) moving D:
        # Substep 1: seat 0 at (19, 20) (boost -> speed 2) moves R into own (20, 20), closing (21, 20) -> owner[21,20]=0!
        #            seat 1 at (21, 19) (no, trail[21,19]=0 would cut 0). Put seat 0 ring wider: y in 18..22!
        g = blank_finals_game()
        for x in range(20, 25):
            g.trail[g.idx(x, 18)] = 0
            g.trail[g.idx(x, 22)] = 0
        for y in range(18, 23):
            g.trail[g.idx(24, y)] = 0
        g.trail[g.idx(20, 19)] = 0
        g.trail[g.idx(20, 21)] = 0
        g.owner[g.idx(20, 20)] = 0
        g.owner[g.idx(21, 20)] = 1
        g.owner[g.idx(21, 19)] = 1
        g.core_state, g.core_holder, g.core_hold_left = 'held', 1, 20  # seat 1 has speed 2
        place(g, 0, 19, 20, 'R')  # in boost zone -> speed 2: step1 (20,20) closes! step2 (21,20)!
        place(g, 1, 21, 19, 'D')  # speed 2: step1 (21,20) [was owner 1 -> closed to 0 -> patched trail=1!], step2 (21,21)
        events = g.step(['R', 'D'])
        # Because substep 1 patched seat 1's trail at (21,20) immediately, seat 0's substep 2 moving onto (21,20) CUTS seat 1!
        self.assertTrue(g.beams[0].alive)
        self.assertFalse(g.beams[1].alive)
        self.assertTrue(any(e['t'] == 'cut' and e['s'] == 0 for e in events))

    @case('L0-065', '超频晶核：标记点 3 区轮换、首刷/预告时序、地面不超时、+30% 闭合、无限易主沿用时长及 40 回合冷却')
    def test_finals_overclock_core_lifecycle(self):
        # 1. Rotation sequence: 3-per-group without consecutive repeats; same map_id shares sequence; core_seed overrides
        g1 = blank_finals_game(map_id='M01')
        g2 = blank_finals_game(map_id='M01')
        g3 = blank_finals_game(map_id='M01', core_seed=99999)
        seq1 = [g1._core_zone_at(i) for i in range(9)]
        seq2 = [g2._core_zone_at(i) for i in range(9)]
        self.assertEqual(seq1, seq2)
        for grp in (seq1[0:3], seq1[3:6], seq1[6:9]):
            self.assertEqual(set(grp), {0, 1, 2})
        self.assertTrue(all(a != b for a, b in zip(seq1, seq1[1:])))
        # Ensure core_seed is NOT leaked in init_message
        self.assertNotIn('core_seed', json.dumps(init_message(g3, 0)))

        # 2. Turn 1..99 cooldown (respawn_in 119..21, pos=None), Turn 100..119 forecast (20..1), Turn 120 spawns on prep!
        g = blank_finals_game(map_id='M01')
        g.prepare_turn()  # turn 1
        c1 = turn_message(g)['finals']['core']
        self.assertEqual((c1['state'], c1['zone_idx'], c1['pos'], c1['respawn_in']), ('cooldown', -1, None, 119))
        self.assertEqual(turn_message(g)['finals']['events'], [])

        # Fast-forward cleanly by stepping turns 1..99
        for _ in range(99):
            place(g, 0, 5, 5, 'U')
            place(g, 1, 35, 35, 'D')
            g.step(['U', 'D'])
        g.prepare_turn()  # turn 100
        c100 = turn_message(g)['finals']['core']
        expected_z0 = g._core_zone_at(0)
        expected_m0 = list(g.map.boost_zones[expected_z0].marker)
        self.assertEqual((c100['state'], c100['zone_idx'], c100['pos'], c100['respawn_in']),
                         ('forecast', expected_z0, expected_m0, 20))

        for _ in range(20):  # turns 100..119
            place(g, 0, 5, 5, 'U')
            place(g, 1, 35, 35, 'D')
            g.step(['U', 'D'])
        g.prepare_turn()  # turn 120
        msg120 = turn_message(g)['finals']
        self.assertEqual((msg120['core']['state'], msg120['core']['zone_idx'], msg120['core']['pos'],
                          msg120['core']['respawn_in']), ('on_ground', expected_z0, expected_m0, 0))
        self.assertTrue(any(e['t'] == 'core_spawn' and e['turn'] == 120 for e in msg120['events']))

        # 3. Ground core persists indefinitely (even after 70 turns!) until picked up
        for _ in range(70):
            place(g, 0, 5, 5, 'U')
            place(g, 1, 35, 35, 'D')
            g.step(['U', 'D'])
        self.assertEqual(g.core_state, 'on_ground')

        # 4. Movement-step pickup gives full 50 turns starting next turn, and +30% closure bonus
        mx, my = expected_m0
        place(g, 0, mx - 1, my, 'R')
        place(g, 1, 35, 35, 'D')
        g.step(['R', 'D'])
        self.assertEqual((g.core_state, g.core_holder, g.core_hold_left), ('held', 0, 50))

        # Closure of 10 face value -> floor(10 * 0.3) = +3 bonus_score
        g.trail = [-1] * len(g.trail)
        for y in range(10, 12):
            for x in range(10, 15):
                g.trail[g.idx(x, y)] = 0  # 10 cells
        g.owner[g.idx(9, 10)] = 0
        place(g, 0, 10, 10, 'L')
        before_bonus = g.bonus_score[0]
        g.step(['L', 'D'])
        self.assertEqual(g.bonus_score[0] - before_bonus, 3)
        self.assertEqual(g.core_hold_left, 49)

        # 5. Unlimited steals preserving remaining hold_left (NOT reset to 50!)
        g.core_hold_left = 10
        # Steal #1: seat 1 cuts seat 0
        g.trail = [-1] * len(g.trail)
        g.trail[g.idx(18, 12)] = 0
        place(g, 0, 19, 12, 'R')
        place(g, 1, 18, 11, 'D')
        g.step(['R', 'D'])
        self.assertEqual((g.core_state, g.core_holder, g.core_hold_left), ('held', 1, 9))

        # Wait 3 turns for seat 0 respawn, then Steal #2: seat 0 cuts seat 1 back!
        for _ in range(3):
            place(g, 1, 35, 35, 'D')
            g.step(['U', 'D'])
        self.assertTrue(g.beams[0].alive)
        self.assertEqual(g.core_hold_left, 6)
        g.trail = [-1] * len(g.trail)
        g.trail[g.idx(18, 12)] = 1
        place(g, 0, 18, 11, 'D')
        place(g, 1, 19, 12, 'R')
        g.step(['D', 'R'])
        self.assertEqual((g.core_state, g.core_holder, g.core_hold_left), ('held', 0, 5))

        # 6. Expire after remaining 5 turns -> core_overload + exact 40-turn cooldown (20 cooldown + 20 forecast -> spawn!)
        for _ in range(4):
            place(g, 0, 5, 5, 'U')
            place(g, 1, 35, 35, 'D')
            g.step(['U', 'D'])
            self.assertEqual(g.core_state, 'held')
        place(g, 0, 5, 5, 'U')
        place(g, 1, 35, 35, 'D')
        events = g.step(['U', 'D'])
        self.assertEqual((g.core_state, g.core_respawn_in), ('cooldown', 40))
        self.assertTrue(any(e['t'] == 'core_overload' for e in events))

        # 20 cooldown turns -> next turn enters forecast at respawn_in=20
        for _ in range(20):
            place(g, 0, 5, 5, 'U')
            place(g, 1, 35, 35, 'D')
            g.step(['U', 'D'])
        g.prepare_turn()
        self.assertEqual((g.core_state, g.core_respawn_in), ('forecast', 20))
        for _ in range(20):
            place(g, 0, 5, 5, 'U')
            place(g, 1, 35, 35, 'D')
            g.step(['U', 'D'])
        g.prepare_turn()
        self.assertEqual(g.core_state, 'on_ground')
        self.assertEqual(g.core_zone_idx, g._core_zone_at(1))

    @case('L0-066', '决赛协议结构（§9）、向后兼容、判负事件保留与 600 回合回放复核')
    def test_finals_protocol_compat_and_replay_verification(self):
        board = generate(101, FINALS_RULESET)
        g = Game(board, stage=FINALS_RULESET, core_seed=2026)
        init_msg = init_message(g, 0)
        self.assertEqual(init_msg['map']['stage'], RULESET)
        self.assertEqual(init_msg['finals'], {'params': dict(FINALS_PARAMS)})

        g.prepare_turn()
        turn_msg = turn_message(g)
        self.assertEqual(set(turn_msg['finals']), {'bonus_score', 'events', 'core'})
        self.assertEqual(set(turn_msg['finals']['core']),
                         {'state', 'zone_idx', 'pos', 'holder', 'hold_left', 'respawn_in'})

        rec = Recorder(g, ['p0', 'p1'])
        self.assertEqual(rec.data['core_seed'], 2026)
        rec.data['observations'].append({'phase': 'startup', 'startup': ['ready', 'ready'],
                                         'init': ['ok', 'ok'], 'exits': [False, False]})
        for t in range(1, g.max_turns + 1):
            g.prepare_turn()
            cmds = ['U' if t % 2 else 'L', 'D' if t % 2 else 'R']
            g.time_us[0] += 100
            g.time_us[1] += 100
            events = g.step(cmds)
            rec.record(cmds, events)
            rec.data['observations'].append({'turn': t, 'status': ['ok', 'ok'], 'us': [100, 100],
                                             'exits': [False, False]})
        rec.data['observations'].append({'phase': 'end', 'reason': g.reason, 'exits': [False, False]})
        replay = rec.finish()
        end_msg = end_message(g)
        self.assertEqual(set(end_msg['finals']), {'bonus_score', 'events'})

        verified = verify_replay(replay)
        self.assertEqual(verified.metrics(), g.metrics())
        self.assertEqual(verified.bonus_score, g.bonus_score)

        tampered = json.loads(json.dumps(replay))
        tampered['frames'][0]['finals']['bonus_score'][0] += 1
        with self.assertRaises(VerificationError):
            verify_replay(tampered)

        # Forfeit during a prepared turn (turn 120) must NOT leak turn 120 prep events into end.finals.events
        g2 = blank_finals_game(map_id='forfeit-prep')
        for _ in range(119):
            place(g2, 0, 5, 5, 'U')
            place(g2, 1, 35, 35, 'D')
            g2.step(['U', 'D'])
        g2.prepare_turn()  # turn 120 spawns core in prep
        self.assertTrue(any(e['t'] == 'core_spawn' and e['turn'] == 120 for e in turn_message(g2)['finals']['events']))
        g2.forfeit(0, 'crash')
        self.assertEqual(end_message(g2)['finals']['events'], [])


class FinalsJudgeIntegrationTests(MatchFixture):
    @case('L0-067', '正式裁判可执行含 core_seed 的 finals 任务并输出可复核归档')
    def test_judge_runs_finals_task(self):
        stage, run_id = FINALS_RULESET, 'run-99.1'
        with http_bots(run_id) as specs:
            request = self.request(stage, run_id)
            request['config']['map'] = {'seed': 77}
            request['config']['core_seed'] = 12345
            task = write_judge_task(self.root / 'task-finals', dict(request, bots=specs))
            output = self.root / 'runs' / run_id
            completed = run_module('judge', '--task', task, '--out', output)
            result = json_object((output / 'result.json').read_bytes())
            self.assertEqual(json.loads(completed.stdout), result)
            self.assertEqual((result['run_id'], result['version'], result['stage']), (run_id, VERSION, stage))
            self.assertEqual((result['turns'], result['errors']), (600, [0, 0]))
            replay = json_object((output / 'replay.json').read_bytes())
            self.assertEqual(replay['core_seed'], 12345)
            verified = run_module('engine', 'verify-replay', output / 'replay.json',
                                  '--log-file', output / 'log.jsonl')
            self.assertEqual(json.loads(verified.stdout), replay['result'])

    @case('L0-068', 'finals-ladder 赛程受理天梯与手动决赛对决，并完成 finals 归档复核结算')
    def test_finals_ladder_phase_and_archive_review(self):
        db = self.root / 'finals-ladder.sqlite'
        archive = self.root / 'archives'
        contest = Contest(db, phase='finals-ladder')
        client = HttpClient(contest_handler(contest))
        duel_id = client.json('/contest/v1/duels', {'sides': TEAMS}, method='POST', status=202)['duel_id']
        requests = [contest.runs.claim(), contest.runs.claim()]
        self.assertEqual([r['rules'] for r in requests], ['finals', 'finals'])
        self.assertEqual(requests[0]['config']['map'], requests[1]['config']['map'])
        self.assertEqual(requests[0]['bots'][::-1], requests[1]['bots'])
        arena = ArenaStub()
        worker = ContestWorker(contest, archive, arena)
        for idx, req in enumerate(requests):
            contest.runs.complete_submission(req['run_id'], 202)
            # Seat 0 faster in game 0, seat 1 faster in game 1 -> same team wins both games cleanly
            bots = [Bot('U', us=100), Bot('D', us=200)] if idx == 0 else [Bot('U', us=200), Bot('D', us=100)]
            self.judge_archive(req, bots, archive_root=archive,
                               started_at='2026-12-10T10:00:00+08:00')
            arena.set_state(req['run_id'], 'finished')
            self.assertTrue(worker.poll_next())
            self.assertTrue(worker.review_next())
        result = client.json(f'/contest/v1/duels/{duel_id}/result')
        self.assertIsNotNone(result['result'])
        self.assertEqual(len(result['result']['games']), 2)
        # Manual finals duel also succeeds under finals-ladder
        manual = contest.duels.accept_manual({'sides': [TEAMS[0], 'bot002'], 'rules': 'finals'})
        self.assertEqual(contest.duels.show(manual['duel_id'], manual=True)['rules'], 'finals')

    @case('L0-069', 'finals 赛程按决赛封存 20 图编排 40 局淘汰赛，且当前 contest.json 指向 finals-ladder')
    def test_finals_formal_phase_and_default_config(self):
        db = self.root / 'finals-formal.sqlite'
        pools = {'finals': sealed_maps('finals')}
        contest = Contest(db, pools, phase='finals')
        client = HttpClient(contest_handler(contest))
        # Formal finals rejects baseline bots
        self.assertEqual(client.json('/contest/v1/duels', {'sides': [TEAMS[0], 'bot002']},
                                     method='POST', status=400)['code'], 'INVALID_DUEL')
        duel_id = client.json('/contest/v1/duels', {'sides': TEAMS}, method='POST', status=202)['duel_id']
        requests = contest.runs.claim_submissions(50)
        self.assertEqual(len(requests), 40)
        self.assertTrue(all(r['rules'] == 'finals' for r in requests))
        # Each consecutive pair shares one of the 20 sealed finals maps with swapped seats
        for i in range(0, 40, 2):
            self.assertEqual(requests[i]['config']['map'], requests[i + 1]['config']['map'])
            self.assertEqual(requests[i]['bots'][::-1], requests[i + 1]['bots'])
        # Production config/contest.json is switched to finals-ladder and loads all 20 finals maps
        from pathlib import Path
        cfg_path = Path(__file__).resolve().parents[1] / 'config' / 'contest.json'
        settings = Settings.load(cfg_path)
        self.assertEqual(settings.phase, 'finals-ladder')
        loaded_pools = load_pools(settings.maps, active_stage='finals')
        self.assertEqual(len(loaded_pools['finals']), 20)
