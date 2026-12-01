"""Stepwise feed switching: continuity, capacity, closure, and recovery."""

import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from flagfederation import GROUPS, open_store
from flagfederation import loads

FIXTURES = Path(__file__).resolve().parent.parent / 'flagfederation' / 'fixtures'


def command(key, op, **args):
    return {'id': key, 'op': op, 'args': args}


class SwitchTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / 'power.sqlite'
        self.store = None
        self.reopen()
        self.addCleanup(lambda: self.store is not None and self.store.close())
        self.store.load(FIXTURES / 'power-setup.jsonl')
        self.ok(command('enroll-spare', 'enroll', sdk='spare', channel='field',
                        registrar='access-board', lease=12, grace=0, emergency_lease=32),
                command('enroll-other', 'enroll', sdk='other', channel='field',
                        registrar='access-board', lease=12, grace=0, emergency_lease=32),
                command('feed-a', 'open_feed', feed='a', units=5),
                command('feed-b', 'open_feed', feed='b', units=5),
                command('load-jia', 'bind_load', feed='a', sdk='deck', units=3),
                command('load-yi', 'bind_load', feed='b', sdk='backup', units=3))

    def reopen(self):
        if self.store is not None:
            self.store.close()
        self.store = open_store(self.db_path)

    def ok(self, *commands):
        values = [self.store.apply(item) for item in commands]
        for value in values:
            self.assertNotEqual(value['status'], 'rejected', value)
        return values[-1]

    def state(self):
        return self.store.read_state()

    def loads(self, sdk):
        return [row for row in self.state()['power_loads']
                if row['sdk'] == sdk and row['state'] in ('active', 'pending')]

    def feeds(self):
        return {row['id']: row for row in self.state()['field_feeds']}

    def assert_capacity_and_bridge_discipline(self):
        """Every feed fits its limit; no terminal is split except while confirming."""
        seen = self.state()['power_loads']
        for key, row in self.feeds().items():
            used = sum(load['units'] for load in seen
                       if load['feed'] == key and load['state'] in ('active', 'pending'))
            self.assertLessEqual(used, row['limit_units'], f'{key} over capacity: {used}')
        for sdk in {load['sdk'] for load in seen}:
            holding = [load for load in seen
                       if load['sdk'] == sdk and load['state'] in ('active', 'pending')]
            if len(holding) == 2:
                # Two feeds may be attached only while the new one waits for
                # confirmation: exactly one pending and one active load.
                self.assertEqual(sorted(load['state'] for load in holding), ['active', 'pending'])

    def run_steps(self, result, *, at=1):
        """Advance the whole plan and verify continuity at every step."""
        values = []
        for _ in result['steps']:
            before = self.loads('deck')
            value = self.ok(command(f'step-{len(values)}', 'advance_switch', switch=result['switch'], at=at))
            values.append(value)
            self.assert_capacity_and_bridge_discipline()
            sdk = value['sdk']
            if value['status'] == 'switch_paused':
                self.assertEqual(self.loads(sdk), [])
            else:
                self.assertTrue(self.loads(sdk), f'{sdk} lost power on {value}')
        return values

    def plan(self, key, moves, **args):
        return self.store.apply(command(key, 'plan_switch', switch=key, moves=moves, **args))

    def test_temporary_feed_allows_zero_interruption_swap(self):
        self.ok(command('feed-c', 'open_feed', feed='c', units=5))
        planned = self.plan('swap', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                            critical=['deck'], temporary=['c'], at=0)
        self.assertEqual((planned['status'], planned['approved'], planned['interrupted']),
                         ('switch_planned', True, []))
        # 乙 stages on C, 甲 moves to B, then 乙 joins A.
        self.assertEqual([(s['action'], s['sdk'], s['feed']) for s in planned['steps']],
                         [('begin', 'backup', 'c'), ('confirm', 'backup', 'c'),
                          ('begin', 'deck', 'b'), ('confirm', 'deck', 'b'),
                          ('begin', 'backup', 'a'), ('confirm', 'backup', 'a')])
        self.run_steps(planned)
        status = self.ok(command('status', 'switch_status', switch='swap'))
        self.assertEqual(status['plan'], 'complete')
        self.assertEqual({(m['sdk'], m['feed'], m['continuity']) for m in status['moves']},
                         {('deck', 'b', True), ('backup', 'a', True)})
        self.assertEqual(status['interrupted'], [])
        self.assertEqual({key: value['used'] for key, value in status['capacity'].items()},
                         {'a': 3, 'b': 3, 'c': 0})
        self.assertTrue(self.store.audit()['verified'])

    def test_approved_window_pauses_only_the_noncritical_terminal(self):
        self.ok(command('window-yi', 'approve_window', window='w-yi', sdk='backup',
                        start=10, end=20, approved_by='lead'))
        planned = self.plan('swap', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                            critical=['deck'], at=10)
        self.assertEqual((planned['status'], planned['approved']), ('switch_planned', True))
        self.assertEqual(planned['interrupted'], ['backup'])
        self.assertEqual([(s['action'], s['sdk']) for s in planned['steps']],
                         [('pause', 'backup'), ('begin', 'deck'), ('confirm', 'deck'), ('resume', 'backup')])
        steps = self.run_steps(planned, at=12)
        self.assertEqual(steps[0]['status'], 'switch_paused')
        self.assertEqual(steps[0]['interrupted'], ['backup'])
        status = self.ok(command('status', 'switch_status', switch='swap'))
        self.assertEqual([m['continuity'] for m in status['moves']], [True, True])
        self.assertEqual(status['interrupted'], [])
        self.assertTrue(self.store.audit()['verified'])

    def test_pause_is_refused_outside_the_approved_window(self):
        self.ok(command('window-yi', 'approve_window', window='w-yi', sdk='backup',
                        start=10, end=20, approved_by='lead'))
        planned = self.plan('swap', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                            critical=['deck'], at=10)
        result = self.store.apply(command('early-pause', 'advance_switch', switch='swap', at=9))
        self.assertEqual((result['status'], result['code']), ('rejected', 'outside_outage_window'))
        self.assertEqual(self.loads('backup'), [row for row in self.state()['power_loads']
                                               if row['sdk'] == 'backup' and row['state'] == 'active'])
        self.run_steps(planned, at=11)
        self.assertTrue(self.store.audit()['verified'])

    def test_without_temporary_or_window_the_plan_is_not_approved(self):
        planned = self.plan('swap', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                            critical=['deck'], at=0)
        self.assertEqual((planned['status'], planned['approved']), ('switch_blocked', False))
        self.assertEqual(planned['steps'], [])
        self.assertEqual(planned['interrupted'], ['backup'])
        self.assertIn({'sdk': 'deck', 'code': 'critical_continuity_at_risk'}, planned['reasons'])
        self.assertNotIn('load_switch_unconfirmed', [row['state'] for row in self.state()['power_loads']])
        refused = self.store.apply(command('run-blocked', 'advance_switch', switch='swap', at=1))
        self.assertEqual((refused['status'], refused['code']), ('rejected', 'switch_not_approved'))
        self.assertEqual([row['feed'] for row in self.loads('deck')], ['a'])

    def test_release_of_old_line_waits_for_confirmation(self):
        self.ok(command('feed-c', 'open_feed', feed='c', units=5),
                command('plan', 'plan_switch', switch='swap',
                        moves=[{'sdk': 'backup', 'feed': 'c'}, {'sdk': 'deck', 'feed': 'b'}],
                        critical=['deck'], temporary=['b'], at=0))
        begun = self.ok(command('begin', 'begin_switch', switch='swap', sdk='backup', at=0))
        self.assertEqual((begun['status'], begun['feed']), ('switch_begun', 'c'))
        held = self.loads('backup')
        self.assertEqual(sorted(row['state'] for row in held), ['active', 'pending'])
        blocked = self.store.apply(command('drop-old', 'release_load', load='load-yi'))
        self.assertEqual((blocked['status'], blocked['code']), ('rejected', 'load_switch_unconfirmed'))
        self.ok(command('confirm', 'confirm_switch', switch='swap', sdk='backup', at=0))
        self.assertEqual([row['feed'] for row in self.loads('backup')], ['c'])
        self.assertEqual(sum(row['feed'] == 'b' and row['state'] == 'active'
                             for row in self.state()['power_loads']), 0)

    def test_closed_feed_style_admission_is_respected_for_temporary_feed(self):
        self.ok(command('feed-c', 'open_feed', feed='c', units=5))
        # While C is open a switch may stage on it...
        planned = self.plan('stage', [{'sdk': 'backup', 'feed': 'c'}, {'sdk': 'deck', 'feed': 'b'}],
                            critical=['deck'], temporary=['b'], at=0)
        self.assertEqual(planned['status'], 'switch_planned')
        self.assertIn(('begin', 'backup', 'c'), [(s['action'], s['sdk'], s['feed'])
                                                for s in planned['steps']])
        # ...but close_feed ends new admission at once, both at bind and at the
        # not-yet-executed step of an already-approved plan.
        self.ok(command('close-c', 'close_feed', feed='c'))
        rejected = self.store.apply(command('late-bind', 'bind_load', feed='c', sdk='other', units=1))
        self.assertEqual((rejected['status'], rejected['code']), ('rejected', 'feed_closed'))
        self.assertEqual(self.loads('backup')[0]['feed'], 'b')  # 乙's old line untouched
        stopped = self.store.apply(command('late-begin', 'begin_switch', switch='stage',
                                           sdk='backup', at=1))
        self.assertEqual((stopped['status'], stopped['code']), ('rejected', 'feed_closed'))
        self.assertEqual([row['feed'] for row in self.loads('backup')], ['b'])

    def test_reopened_feed_keeps_completed_move_and_historical_reservations(self):
        self.ok(command('feed-c', 'open_feed', feed='c', units=5))
        self.plan('swap', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                  critical=['deck'], temporary=['c'], at=0)
        for index in range(4):
            self.ok(command(f'early-{index}', 'advance_switch', switch='swap', at=index))
        self.ok(command('maintenance-a', 'close_feed', feed='a'))
        # A historical load on the closed feed survives and keeps its units.
        self.assertEqual([row['feed'] for row in self.loads('deck')], ['b'])
        reopened = self.ok(command('reopen-a', 'open_feed', feed='a', units=5))
        self.assertEqual(reopened['status'], 'feed_reopened')
        # The confirmed deck->b move is not reverted by the reopen.
        self.assertEqual([row['feed'] for row in self.loads('deck')], ['b'])

    def test_plan_approved_before_close_is_stopped_at_the_step(self):
        self.ok(command('feed-c', 'open_feed', feed='c', units=5))
        planned = self.plan('swap', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                            critical=['deck'], temporary=['c'], at=0)
        self.assertEqual(planned['status'], 'switch_planned')
        self.ok(command('close-c', 'close_feed', feed='c'))
        step = self.store.apply(command('begin-after-close', 'begin_switch', switch='swap', sdk='backup', at=1))
        self.assertEqual((step['status'], step['code']), ('rejected', 'feed_closed'))
        self.assertEqual(self.loads('backup')[0]['feed'], 'b')
        replanned = self.store.apply(command('replan', 'replan_switch', switch='swap', at=1))
        self.assertEqual((replanned['status'], replanned['approved']), ('switch_blocked', False))
        self.assertEqual(replanned['interrupted'], ['backup'])
        self.assertTrue(self.store.audit()['verified'])

    def test_plan_approved_with_window_survives_temporary_closure(self):
        self.ok(command('feed-c', 'open_feed', feed='c', units=5),
                command('window-yi', 'approve_window', window='w-yi', sdk='backup',
                        start=10, end=20, approved_by='lead'))
        # No temporary feed is nominated, so the approved plan waits for 乙's
        # outage window rather than depending on C.
        planned = self.plan('swap', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                            critical=['deck'], at=10)
        self.assertEqual(planned['status'], 'switch_planned')
        self.assertEqual(planned['interrupted'], ['backup'])
        self.ok(command('close-c', 'close_feed', feed='c'))
        steps = self.run_steps(planned, at=12)
        self.assertEqual([step['status'] for step in steps],
                         ['switch_paused', 'switch_begun', 'switch_confirmed', 'switch_resumed'])
        self.assertNotIn('c', {row['feed'] for row in self.state()['power_loads']
                              if row['state'] in ('active', 'pending')})

    def test_completed_critical_move_survives_maintenance_reopen_and_restart(self):
        self.ok(command('feed-c', 'open_feed', feed='c', units=5))
        planned = self.plan('swap', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                            critical=['deck'], temporary=['c'], at=0)
        for index in range(4):  # 乙 -> C, 甲 -> B confirmed
            value = self.ok(command(f'early-{index}', 'advance_switch', switch='swap', at=index))
            self.assert_capacity_and_bridge_discipline()
        self.assertEqual([row['feed'] for row in self.loads('deck')], ['b'])
        self.ok(command('maintenance-a', 'close_feed', feed='a'))
        self.assertEqual(self.loads('deck')[0]['feed'], 'b')  # critical move stays valid
        stopped = self.store.apply(command('next-closed', 'advance_switch', switch='swap', at=5))
        self.assertEqual((stopped['status'], stopped['code']), ('rejected', 'feed_closed'))
        self.reopen()
        self.assertEqual([row['feed'] for row in self.loads('deck')], ['b'])
        reopened = self.ok(command('reopen-a', 'open_feed', feed='a', units=5))
        self.assertEqual((reopened['status'], reopened['occupied']), ('feed_reopened', 0))
        replanned = self.store.apply(command('replan', 'replan_switch', switch='swap', at=6))
        self.assertEqual((replanned['status'], replanned['approved']), ('switch_replanned', True))
        self.assertEqual(replanned['completed'], ['deck'])
        self.assertEqual([(s['action'], s['sdk'], s['feed']) for s in replanned['steps']],
                         [('begin', 'backup', 'a'), ('confirm', 'backup', 'a')])
        self.run_steps(replanned, at=6)
        status = self.ok(command('status', 'switch_status', switch='swap'))
        self.assertEqual({(m['sdk'], m['feed'], m['continuity']) for m in status['moves']},
                         {('deck', 'b', True), ('backup', 'a', True)})
        self.reopen()
        after = self.state()
        self.assertEqual([row['feed'] for row in after['power_loads']
                          if row['sdk'] == 'deck' and row['state'] == 'active'], ['b'])
        self.assertTrue(self.store.audit()['verified'])

    def test_replan_counts_actual_occupancy_and_named_interruptions(self):
        self.ok(command('spare-a', 'bind_load', feed='a', sdk='spare', units=2),
                command('feed-c', 'open_feed', feed='c', units=3))
        # Only one 3-unit terminal fits on C: 乙 stages there, 甲 then reaches
        # B, and 乙's last leg to A has to wait for 甲 to leave A.
        planned = self.plan('partial', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                            critical=['deck'], temporary=['c'], at=0)
        self.assertEqual((planned['status'], planned['approved'], planned['interrupted']),
                         ('switch_planned', True, []))
        self.ok(command('stage-1', 'advance_switch', switch='partial', at=1))
        self.ok(command('stage-2', 'advance_switch', switch='partial', at=1))
        self.assertEqual([row['feed'] for row in self.loads('backup')], ['c'])
        # A real interruption: the spare terminal's load is dropped, so A has
        # room for 乙 but 乙 is yet to move. Recompute from what actually stands.
        self.ok(command('spare-gone', 'release_load', load='spare-a'))
        replanned = self.store.apply(command('replan', 'replan_switch', switch='partial', at=2))
        self.assertEqual(replanned['status'], 'switch_replanned')
        self.assertEqual(replanned['completed'], [])
        self.assertEqual(replanned['currently_interrupted'], [])
        self.assertEqual([(s['action'], s['sdk'], s['feed']) for s in replanned['steps']],
                         [('begin', 'deck', 'b'), ('confirm', 'deck', 'b'),
                          ('begin', 'backup', 'a'), ('confirm', 'backup', 'a')])
        self.assertEqual({key: value['used'] for key, value in replanned['capacity'].items()},
                         {'a': 3, 'b': 0, 'c': 3})  # 甲 on A, 乙 on C; B is still only planned
        self.run_steps(replanned, at=2)
        status = self.ok(command('status', 'switch_status', switch='partial'))
        self.assertEqual({(m['sdk'], m['feed'], m['continuity']) for m in status['moves']},
                         {('deck', 'b', True), ('backup', 'a', True)})
        self.assertEqual(status['interrupted'], [])
        self.assertTrue(self.store.audit()['verified'])

    def test_replan_reports_terminals_actually_interrupted(self):
        self.ok(command('spare-a', 'bind_load', feed='a', sdk='spare', units=2),
                command('window-yi', 'approve_window', window='w-yi', sdk='backup',
                        start=40, end=50, approved_by='lead'))
        # No standby feed: the only legal route pauses 乙 in its approved window.
        planned = self.plan('pause-swap', [{'sdk': 'deck', 'feed': 'b'}, {'sdk': 'backup', 'feed': 'a'}],
                            critical=['deck'], at=40)
        self.assertEqual((planned['status'], planned['interrupted']), ('switch_planned', ['backup']))
        self.ok(command('pause-step', 'advance_switch', switch='pause-swap', at=41))
        self.assertEqual(self.loads('backup'), [])
        rest = self.store.apply(command('replan', 'replan_switch', switch='pause-swap', at=42))
        self.assertEqual((rest['status'], rest['approved']), ('switch_replanned', True))
        # 乙 remains paused and is named as actually interrupted; planning does
        # not silently restore it to the old line.
        self.assertEqual(rest['currently_interrupted'], ['backup'])
        self.assertEqual(rest['interrupted'], ['backup'])
        self.assertEqual(self.loads('backup'), [])
        self.assertIn(('resume', 'backup', 'a'), [(s['action'], s['sdk'], s['feed'])
                                                  for s in rest['steps']])
        self.assertTrue(self.store.audit()['verified'])


if __name__ == '__main__':
    unittest.main()
