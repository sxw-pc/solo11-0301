"""Repair handoff acceptance and regression tests.

Covers the field narrative: a physical-locked / policy-open mismatch becomes a
repair handoff; the new version first proves itself on a separate test cabinet;
temporary routing keeps service alive there while the original cabinet stays
suspended; only a scope-matched, post-boundary, genuinely re-observed retest on
the device assigned to the handoff closes the old exception and reopens the
original trial service.

Mandated regressions exercised here:
* new/old version concurrent attribution (test-cabinet credentials can never
  close the original ticket; an earlier v1 success cannot offset a later mismatch);
* missing observation (``unobserved`` / no redo can never be written as fixed).
"""

import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from flagfederation import GROUPS, open_store
from flagfederation.evaluation import evaluation_evidence

FIXTURES = Path(__file__).resolve().parent.parent / 'flagfederation' / 'fixtures'
REPO_ROOT = Path(__file__).resolve().parents[1]
KIT = 'lab/after-hours'
TRAINED = 'training/cleared'
TEAM = 'access-board'
LEAD = 'lead'
RIGGER = 'rigger-ri'
NIGHT_LEAD = 'night-lead'


def command(key, op, **args):
    return {'id': key, 'op': op, 'args': args}


def clause(key, op, **args):
    return dict(key=key, op=op, **args)


def rule(name, weight, *when):
    return dict(id=name, when=list(when), allocation=weight)


def feature(safe='locked', default='locked', variants=('locked', 'open'), epoch=1, deps=None, rules=()):
    return dict(safe=safe, default=default, variants=list(variants), epoch=epoch,
                prerequisites=deps or {}, rules=list(rules))


def lab_v1():
    return feature(deps={TRAINED: 'yes'}, rules=[
        rule('night', {'locked': 0, 'open': 10_000}, clause('shift', 'eq', value='night'))])


def lab_v2_fixed():
    """Corrected generation: the night queue now allocates every subject to locked."""
    return feature(epoch=2, deps={TRAINED: 'yes'}, rules=[
        rule('night', {'locked': 10_000, 'open': 0}, clause('shift', 'eq', value='night'))])


def trained():
    return feature(safe='no', default='yes', variants=('no', 'yes'), rules=[])


def catalog_v1_commands():
    return [
        command('space-lab', 'space', name='lab', owner='lab-editor'),
        command('space-training', 'space', name='training', owner='training-editor'),
        command('channel-field', 'channel', name='field', owner=TEAM),
        command('lab-r1', 'revise', space='lab', owner='lab-editor', expect=0, revision=1,
                flags={'after-hours': lab_v1()}),
        command('training-r1', 'revise', space='training', owner='training-editor', expect=0,
                revision=1, flags={'cleared': trained()}),
        command('field-b1', 'seal', channel='field', owner=TEAM, expect=0, revision=1,
                releases={'lab': 1, 'training': 1}),
    ]


def catalog_v2_commands():
    return [
        command('lab-r2', 'revise', space='lab', owner='lab-editor', expect=1, revision=2,
                flags={'after-hours': lab_v2_fixed()}),
        command('field-b2', 'seal', channel='field', owner=TEAM, expect=1, revision=2,
                releases={'lab': 2, 'training': 1}),
    ]


def enroll(sdk):
    return command('enroll-' + sdk, 'enroll', sdk=sdk, channel='field', registrar=TEAM,
                   lease=12, grace=0, emergency_lease=32)


def evaluate(key, sdk, at, subject='jo', attrs=None):
    return command(key, 'evaluate', sdk=sdk, subject=subject, flag=KIT, at=at,
                   attributes={'shift': 'night'} if attrs is None else attrs)


class RepairHandoffTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / 'repair.sqlite'
        self.store = open_store(self.db_path)
        self.addCleanup(lambda: self.store.close())
        self.digests = {}
        self.v2_published = False
        self._build_v1_world()

    def reopen(self):
        self.store.close()
        self.store = open_store(self.db_path)

    def apply(self, item):
        return self.store.apply(item)

    def ok(self, *items):
        values = [self.apply(item) for item in items]
        for value in values:
            self.assertNotEqual(value['status'], 'rejected', value)
        return values

    def rejected(self, item, code):
        result = self.apply(item)
        self.assertEqual((result['status'], result['code']), ('rejected', code), result)
        return result

    def rows(self, name):
        return self.store.read_state()[name]

    def row(self, table, key, value):
        return next(r for r in self.rows(table) if r[key] == value)

    def _build_v1_world(self):
        values = self.ok(*catalog_v1_commands(), enroll('deck'), enroll('test-deck'))
        self.digests[1] = next(v['digest'] for v in values if v.get('status') == 'bundle_sealed')
        self.ok(command('deck-bundle-v1', 'sync_bundle', sdk='deck', revision=1,
                        digest=self.digests[1], at=0),
                command('deck-emergency', 'sync_emergency', sdk='deck', at=0))

    def publish_v2(self):
        if not self.v2_published:
            values = self.ok(*catalog_v2_commands())
            self.digests[2] = next(v['digest'] for v in values
                                   if v.get('status') == 'bundle_sealed')
            self.v2_published = True
        return self.digests[2]

    def setup_test_cabinet(self, at=3):
        digest = self.publish_v2()
        self.ok(command('test-bundle-v2', 'sync_bundle', sdk='test-deck', revision=2,
                        digest=digest, at=at),
                command('test-emergency', 'sync_emergency', sdk='test-deck', at=at))

    def stage_original_mismatch(self, *, eval_key='night-jo', at=1, observed='locked',
                                plan_key='round-1', report_key='observed-locked',
                                owner=LEAD, opens=1, closes=3, expected='open'):
        self.ok(evaluate(eval_key, 'deck', at))
        self.ok(command(plan_key, 'plan_inspection', sdk='deck', flag=KIT, owner=owner,
                        opens=opens, closes=closes, expected=expected))
        report = self.ok(command(report_key, 'file_inspection', order=plan_key, owner=owner,
                                 evaluation=eval_key, observed=observed))[-1]
        self.assertEqual(report['outcome'], 'mismatch')
        return report

    def stage_test_cabinet_match(self):
        self.setup_test_cabinet()
        self.ok(evaluate('test-jo-eval', 'test-deck', 4))
        self.ok(command('test-round', 'plan_inspection', sdk='test-deck', flag=KIT,
                        owner=NIGHT_LEAD, opens=3, closes=6, expected='locked'))
        report = self.ok(command('test-match-report', 'file_inspection', order='test-round',
                                 owner=NIGHT_LEAD, evaluation='test-jo-eval', observed='locked'))[-1]
        self.assertEqual(report['outcome'], 'matched')
        return report

    def handoff(self, ticket='h1', report='observed-locked', assignee=RIGGER,
                assigned_sdk='deck', at=2):
        return self.ok(command(ticket, 'handoff_exception', report=report, assignee=assignee,
                               assigned_sdk=assigned_sdk, at=at))[-1]

    def repair_and_retest_original(self, *, ticket='h1', boundary='repair-boundary',
                                   retest_obs='deck-retest-obs', retest_eval='deck-retest-eval',
                                   close='close-h1', at_boundary=6, at_eval=7, at_close=8,
                                   observed='locked'):
        self.ok(command('deck-bundle-v2', 'sync_bundle', sdk='deck', revision=2,
                        digest=self.digests[2], at=at_boundary))
        self.ok(command(boundary, 'record_repair', ticket=ticket, assignee=RIGGER,
                        at=at_boundary, installation='deck-bundle-v2',
                        change='install-corrected-bundle'))
        self.ok(evaluate(retest_eval, 'deck', at_eval))
        filed = self.ok(command(retest_obs, 'file_retest', order='round-1', owner=RIGGER,
                                evaluation=retest_eval, observed=observed))[-1]
        closed = self.ok(command(close, 'conclude_handoff', ticket=ticket, retest=retest_obs,
                                  boundary=boundary, at=at_close))[-1]
        return filed, closed

    def test_acceptance_mismatch_handoff_route_and_qualified_reopen(self):
        self.stage_original_mismatch()
        self.stage_test_cabinet_match()
        ticket = self.handoff()
        self.assertEqual(ticket['status'], 'exception_handoff_accepted')
        self.assertEqual(ticket['service_state'], 'suspended')
        self.assertEqual(ticket['original_decision'], {
            'evaluation': 'night-jo', 'variant': 'open', 'reason': 'assigned', 'eligible': True,
            'bundle_revision': 1, 'bundle_digest': self.digests[1], 'lease_state': 'fresh'})
        frozen = self.row('repair_handoffs', 'id', 'h1')
        self.assertEqual(frozen['status'], 'open')
        self.assertEqual((frozen['evaluation'], frozen['observed'], frozen['expected']),
                         ('night-jo', 'locked', 'open'))
        self.assertEqual((frozen['original_variant'], frozen['original_reason'],
                          frozen['bundle_revision']), ('open', 'assigned', 1))

        # Service continuity: tasks may be temporarily routed to the new test cabinet.
        route = self.ok(command('route-test', 'reroute_trial', ticket='h1', to_sdk='test-deck',
                                actor=RIGGER, at=5))[-1]
        self.assertEqual((route['source_service_state'], route['target_service_state']),
                         ('suspended', 'active'))
        self.assertEqual(route['supporting_report'], 'test-match-report')
        source_service = self.row('trial_services', 'sdk', 'deck')
        self.assertEqual((source_service['flag'], source_service['state'],
                          source_service['route_to'], source_service['ticket']),
                         (KIT, 'suspended', 'test-deck', 'h1'))
        target_service = self.row('trial_services', 'sdk', 'test-deck')
        self.assertEqual(target_service['state'], 'active')

        # The test cabinet's matching credentials cannot close the original ticket:
        # its evaluation is out of the original order's device scope.
        self.rejected(command('cross-file', 'file_retest', order='round-1', owner=RIGGER,
                              evaluation='test-jo-eval', observed='locked'),
                      'inspection_scope_mismatch')
        self.ok(command('test-retest', 'file_retest', order='test-round', owner=NIGHT_LEAD,
                        evaluation='test-jo-eval', observed='locked'))
        self.rejected(command('cross-close', 'conclude_handoff', ticket='h1',
                               retest='test-retest', at=6), 'retest_wrong_order')
        self.assertEqual(self.row('repair_handoffs', 'id', 'h1')['status'], 'open')

        # Legal new-version sync on the original cabinet plus a process restart must
        # not erase or auto-close the old exception or its original reasoning.
        self.ok(command('deck-bundle-v2', 'sync_bundle', sdk='deck', revision=2,
                        digest=self.digests[2], at=6))
        self.reopen()
        ticket_view = self.apply(command('ticket-after-restart', 'repair_ticket', ticket='h1'))
        self.assertEqual(ticket_view['ticket']['status'], 'open')
        self.assertEqual(ticket_view['ticket']['original_reason'], 'assigned')
        self.assertEqual(ticket_view['ticket']['original_variant'], 'open')
        self.assertEqual(ticket_view['ticket']['bundle_revision'], 1)
        self.assertEqual(ticket_view['evidence']['bundle_digest'], self.digests[1])
        self.assertEqual(ticket_view['evidence']['trace'][KIT]['reason'], 'assigned')
        self.assertEqual(ticket_view['evidence']['trace'][KIT]['revision'], 1)
        original_receipt = evaluation_evidence(self.store.db, 'night-jo')
        self.assertEqual(original_receipt['bundle']['revision'], 1)
        self.assertEqual(original_receipt['evaluation']['reason'], 'assigned')

        # Repair completion on the original cabinet + qualified retest reopens it.
        self.ok(command('repair-boundary', 'record_repair', ticket='h1', assignee=RIGGER, at=6,
                        installation='deck-bundle-v2'))
        retest_eval = self.ok(evaluate('deck-retest-eval', 'deck', 7))[-1]
        self.assertEqual((retest_eval['variant'], retest_eval['reason'],
                          retest_eval['bundle']), ('locked', 'assigned', 2))
        self.ok(command('deck-retest-obs', 'file_retest', order='round-1', owner=RIGGER,
                        evaluation='deck-retest-eval', observed='locked'))
        closed = self.ok(command('close-h1', 'conclude_handoff', ticket='h1',
                                 retest='deck-retest-obs', boundary='repair-boundary', at=8))[-1]
        self.assertEqual(closed['conclusion'], 'reopened')
        self.assertEqual(closed['service_state'], 'active')
        self.assertEqual(closed['retest_variant'], 'locked')

        self.reopen()
        ticket = self.row('repair_handoffs', 'id', 'h1')
        self.assertEqual((ticket['status'], ticket['conclusion'], ticket['closing_retest'],
                          ticket['closing_boundary'], ticket['closed_at']),
                         ('closed', 'reopened', 'deck-retest-obs', 'repair-boundary', 8))
        service = self.row('trial_services', 'sdk', 'deck')
        self.assertEqual((service['state'], service['route_to']), ('active', None))
        # The temporary route history and the test cabinet's independent service remain.
        self.assertEqual([r['to_sdk'] for r in self.rows('service_routes')], ['test-deck'])
        self.assertEqual(self.row('trial_services', 'sdk', 'test-deck')['state'], 'active')
        # The original mismatch report and the test cabinet match both survive untouched.
        reports = {(r['command']): r['outcome'] for r in self.rows('inspection_reports')}
        self.assertEqual(reports['observed-locked'], 'mismatch')
        self.assertEqual(reports['test-match-report'], 'matched')
        self.assertTrue(self.store.audit()['verified'])

    def test_new_and_old_versions_are_attributed_independently(self):
        # An earlier successful v1 inspection on the same cabinet is an independent
        # record and must not offset the later independent mismatch.
        self.ok(evaluate('jo-success-eval', 'deck', 1))
        self.ok(command('round-0', 'plan_inspection', sdk='deck', flag=KIT, owner=LEAD,
                        opens=1, closes=2, expected='open'))
        self.ok(command('success-report', 'file_inspection', order='round-0', owner=LEAD,
                        evaluation='jo-success-eval', observed='open'))
        self.stage_original_mismatch(eval_key='night-jo', at=2, opens=2, closes=4)
        self.stage_test_cabinet_match()
        self.handoff(ticket='h-old')

        handoff = self.row('repair_handoffs', 'id', 'h-old')
        self.assertEqual(handoff['evaluation'], 'night-jo')
        self.assertEqual(handoff['original_reason'], 'sticky_assignment')
        self.assertEqual([r['id'] for r in self.rows('repair_handoffs')], ['h-old'])

        # The v2 installation is the designated repair boundary on the original cabinet.
        self.ok(command('deck-bundle-v2', 'sync_bundle', sdk='deck', revision=2,
                        digest=self.digests[2], at=6))
        self.ok(command('boundary-old', 'record_repair', ticket='h-old', assignee=RIGGER, at=6,
                        installation='deck-bundle-v2'))
        self.ok(command('old-success-retest', 'file_retest', order='round-1', owner=RIGGER,
                        evaluation='jo-success-eval', observed='open'))
        self.rejected(command('close-with-old-success', 'conclude_handoff', ticket='h-old',
                               retest='old-success-retest', boundary='boundary-old', at=7),
                      'retest_before_repair_boundary')
        # A retest citing the original mismatch evaluation is rejected outright.
        self.ok(command('original-eval-retest', 'file_retest', order='round-1', owner=RIGGER,
                         evaluation='night-jo', observed='locked'))
        self.rejected(command('close-with-original', 'conclude_handoff', ticket='h-old',
                               retest='original-eval-retest', boundary='boundary-old', at=7),
                      'retest_reuses_original_evaluation')
        # The test cabinet's v2 match is attributed to test-deck and cannot close h-old.
        self.ok(command('test-retest-2', 'file_retest', order='test-round', owner=NIGHT_LEAD,
                         evaluation='test-jo-eval', observed='locked'))
        self.rejected(command('close-with-test-creds', 'conclude_handoff', ticket='h-old',
                               retest='test-retest-2', boundary='boundary-old', at=7),
                      'retest_wrong_order')
        self.assertEqual(self.row('repair_handoffs', 'id', 'h-old')['status'], 'open')
        self.assertEqual(self.row('trial_services', 'sdk', 'deck')['state'], 'suspended')
        self.assertTrue(self.store.audit()['verified'])

    def test_closing_one_exception_keeps_service_suspended_while_another_is_open(self):
        self.stage_original_mismatch()
        # A later, independent mismatch on the same flag position must not be
        # cancelled by the first ticket's repair or by any earlier success.
        self.ok(evaluate('later-eval', 'deck', 4))
        self.ok(command('round-2', 'plan_inspection', sdk='deck', flag=KIT, owner=LEAD,
                        opens=4, closes=6, expected='open'))
        self.ok(command('later-mismatch', 'file_inspection', order='round-2', owner=LEAD,
                        evaluation='later-eval', observed='locked'))
        self.handoff(ticket='h1', report='observed-locked', at=2)
        self.handoff(ticket='h2', report='later-mismatch', at=5)
        self.assertEqual(self.row('trial_services', 'sdk', 'deck')['ticket'], 'h2')

        digest2 = self.publish_v2()
        self.ok(command('deck-bundle-v2', 'sync_bundle', sdk='deck', revision=2,
                        digest=digest2, at=6))
        self.ok(command('boundary-h1', 'record_repair', ticket='h1', assignee=RIGGER, at=6,
                        installation='deck-bundle-v2'))
        self.ok(evaluate('h1-retest-eval', 'deck', 7))
        self.ok(command('h1-retest-obs', 'file_retest', order='round-1', owner=RIGGER,
                        evaluation='h1-retest-eval', observed='locked'))
        closed_h1 = self.ok(command('close-h1', 'conclude_handoff', ticket='h1',
                                    retest='h1-retest-obs', boundary='boundary-h1', at=8))[-1]
        self.assertEqual(closed_h1['conclusion'], 'reopened')
        self.assertEqual(closed_h1['service_state'], 'suspended')
        service = self.row('trial_services', 'sdk', 'deck')
        self.assertEqual((service['state'], service['ticket']), ('suspended', 'h2'))
        self.assertEqual(self.row('repair_handoffs', 'id', 'h2')['status'], 'open')

        # The later independent exception gets its own scope-matched retest before reopen.
        self.ok(command('boundary-h2', 'record_repair', ticket='h2', assignee=RIGGER, at=6,
                        installation='deck-bundle-v2'))
        self.ok(evaluate('h2-retest-eval', 'deck', 8))
        self.ok(command('h2-retest-obs', 'file_retest', order='round-2', owner=RIGGER,
                        evaluation='h2-retest-eval', observed='locked'))
        closed_h2 = self.ok(command('close-h2', 'conclude_handoff', ticket='h2',
                                    retest='h2-retest-obs', boundary='boundary-h2', at=9))[-1]
        self.assertEqual(closed_h2['service_state'], 'active')
        self.assertEqual(self.row('trial_services', 'sdk', 'deck')['state'], 'active')
        self.assertTrue(self.store.audit()['verified'])

    def test_missing_observation_or_unrepaired_reading_never_closes(self):
        self.stage_original_mismatch()
        self.handoff(ticket='h-missing')
        digest2 = self.publish_v2()
        self.ok(command('deck-bundle-v2', 'sync_bundle', sdk='deck', revision=2,
                        digest=digest2, at=6))
        self.ok(command('boundary-missing', 'record_repair', ticket='h-missing', assignee=RIGGER,
                        at=6, installation='deck-bundle-v2'))
        self.ok(evaluate('deck-retest-eval', 'deck', 7))

        # A redo that could not be visually confirmed is recorded but cannot close.
        self.ok(command('unobserved-retest', 'file_retest', order='round-1', owner=RIGGER,
                         evaluation='deck-retest-eval', observed='unobserved'))
        self.rejected(command('close-unobserved', 'conclude_handoff', ticket='h-missing',
                               retest='unobserved-retest', boundary='boundary-missing', at=8),
                      'retest_observation_missing')
        self.assertEqual(self.row('repair_handoffs', 'id', 'h-missing')['status'], 'open')
        self.assertEqual(self.row('trial_services', 'sdk', 'deck')['state'], 'suspended')

        # A real observation that still contradicts the fresh decision is not a fix.
        # Use a second fresh evaluation so the unique-retest rule is satisfied.
        self.ok(evaluate('deck-retest-eval-2', 'deck', 8, subject='jo'))
        self.ok(command('still-locked-retest', 'file_retest', order='round-1', owner=RIGGER,
                         evaluation='deck-retest-eval-2', observed='open'))
        self.rejected(command('close-still-mismatch', 'conclude_handoff', ticket='h-missing',
                               retest='still-locked-retest', boundary='boundary-missing', at=9),
                      'retest_observation_still_mismatch')
        self.assertEqual(self.row('repair_handoffs', 'id', 'h-missing')['status'], 'open')
        self.assertTrue(self.store.audit()['verified'])

    def test_retest_must_come_from_assigned_device(self):
        self.stage_original_mismatch()
        digest2 = self.publish_v2()
        # The handoff assigns the repair person to the test cabinet; the deck
        # exception scope is then not covered by that assignment.
        self.handoff(ticket='h-assign', assigned_sdk='test-deck', at=2)
        self.ok(command('test-bundle-v2-alt', 'sync_bundle', sdk='test-deck', revision=2,
                        digest=digest2, at=5))
        self.ok(command('boundary-assign', 'record_repair', ticket='h-assign', assignee=RIGGER,
                        at=5, installation='test-bundle-v2-alt'))
        self.ok(evaluate('deck-retest-eval', 'deck', 7))
        self.ok(command('deck-retest-obs', 'file_retest', order='round-1', owner=RIGGER,
                         evaluation='deck-retest-eval', observed='locked'))
        self.rejected(command('close-wrong-assigned-device', 'conclude_handoff',
                               ticket='h-assign', retest='deck-retest-obs',
                               boundary='boundary-assign', at=8),
                      'retest_device_not_assigned')
        self.assertEqual(self.row('repair_handoffs', 'id', 'h-assign')['status'], 'open')

    def test_handoff_requires_mismatch_and_rejects_duplicate_and_bad_actor(self):
        self.stage_test_cabinet_match()
        self.rejected(command('handoff-matched', 'handoff_exception', report='test-match-report',
                               assignee=RIGGER, assigned_sdk='test-deck', at=2),
                      'handoff_requires_mismatch')
        self.stage_original_mismatch()
        self.ok(command('h1', 'handoff_exception', report='observed-locked', assignee=RIGGER,
                        assigned_sdk='deck', at=2))
        self.rejected(command('handoff-dup', 'handoff_exception', report='observed-locked',
                               assignee=RIGGER, assigned_sdk='deck', at=2),
                      'exception_already_handed')
        self.rejected(command('repair-wrong-actor', 'record_repair', ticket='h1',
                               assignee='someone-else', at=3, change='reseal'),
                      'wrong_handoff_assignee')
        self.rejected(command('route-bad-actor', 'reroute_trial', ticket='h1',
                               to_sdk='test-deck', actor='stranger', at=4),
                      'route_not_authorized')
        self.rejected(command('route-self', 'reroute_trial', ticket='h1', to_sdk='deck',
                               actor=RIGGER, at=4), 'route_target_is_source')
        self.rejected(command('boundary-no-change', 'record_repair', ticket='h1',
                               assignee=RIGGER, at=3), 'repair_boundary_unspecified')
        self.rejected(command('close-no-boundary', 'conclude_handoff', ticket='h1',
                               retest='whatever', at=4), 'unknown_retest')

    def test_repair_fixture_files_walk_the_acceptance_and_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'repair-fixtures.sqlite'
            with closing(open_store(database)) as desk:
                setup = desk.load(FIXTURES / 'repair-setup.jsonl')
                self.assertFalse(any(r.get('status') == 'rejected' for r in setup), setup)
                normal = desk.load(FIXTURES / 'repair-normal.jsonl', GROUPS['repair'])
                self.assertFalse(any(r.get('status') == 'rejected' for r in normal), normal)
                ticket = next(r for r in desk.read_state()['repair_handoffs'] if r['id'] == 'h1')
                self.assertEqual((ticket['status'], ticket['conclusion']), ('closed', 'reopened'))
                service = next(r for r in desk.read_state()['trial_services']
                               if r['sdk'] == 'deck' and r['flag'] == KIT)
                self.assertEqual(service['state'], 'active')
                self.assertTrue(desk.audit()['verified'])
            with closing(open_store(database)) as desk:
                self.assertTrue(desk.audit()['verified'])

    def test_repair_cli_group_runs_setup_then_normal_file(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'repair-cli.sqlite'
            base = [sys.executable, '-B', '-m', 'flagfederation', '--db', str(database)]
            setup = subprocess.run([*base, 'apply', str(FIXTURES / 'repair-setup.jsonl')],
                                   cwd=REPO_ROOT, check=True, capture_output=True, text=True)
            self.assertIn('bundle_sealed', setup.stdout)
            walk = subprocess.run([*base, 'repair', str(FIXTURES / 'repair-normal.jsonl')],
                                  cwd=REPO_ROOT, check=True, capture_output=True, text=True)
            self.assertIn('handoff_closed', walk.stdout)
            audit = subprocess.run([*base, 'audit'], cwd=REPO_ROOT, check=True,
                                  capture_output=True, text=True)
            self.assertTrue(json.loads(audit.stdout)['verified'], audit.stderr)


if __name__ == '__main__':
    unittest.main()
