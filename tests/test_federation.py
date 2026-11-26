import itertools
import json
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from flagfederation import GROUPS, open_store
from flagfederation.journal import RuleError
from flagfederation.rules import BASIS, bucket, variant_at

FIXTURES = Path(__file__).resolve().parents[1] / 'flagfederation' / 'fixtures'
KIT = 'lab/after-hours'
TRAINED = 'training/cleared'
SCORE = 'training/scored'
TEAM = 'access-board'


def command(key, op, **args):
    return {'id': key, 'op': op, 'args': args}


def clause(key, op, **args):
    return dict(key=key, op=op, **args)


def rule(name, weight, *when):
    return dict(id=name, when=list(when), allocation=weight)


def feature(safe='locked', default='locked', variants=('locked', 'open'), epoch=1, deps=None, rules=()):
    return dict(safe=safe, default=default, variants=list(variants), epoch=epoch,
                prerequisites=deps or {}, rules=list(rules))


def lab(*, epoch=1, open_weight=10_000, deps=None, variants=('locked', 'open')):
    weights = dict.fromkeys(variants, 0)
    weights['locked'], weights['open'] = 10_000 - open_weight, open_weight
    return feature(variants=variants, epoch=epoch, deps={TRAINED: 'yes'} if deps is None else deps,
                   rules=[rule('night', weights, clause('shift', 'eq', value='night'))])


def trained(default='yes', epoch=1, **args):
    return feature(safe='no', default=default, variants=('no', 'yes'), epoch=epoch, **args)


def space(name):
    return command('space-' + name, 'space', name=name, owner=name + '-editor')


def channel(name='field'):
    return command('channel-' + name, 'channel', name=name, owner=TEAM)


def revision(name, version, flags, key=None, owner=None):
    return command(key or f'{name}-r{version}', 'revise', space=name, owner=owner or name + '-editor',
                   expect=version - 1, revision=version, flags=flags)


def seal(number=1, releases=None, key=None, chan='field', owner=TEAM):
    return command(key or f'{chan}-b{number}', 'seal', channel=chan, owner=owner, expect=number - 1,
                   revision=number, releases={'lab': 1, 'training': 1} if releases is None else releases)


def enroll(sdk='deck', *, lease=12, grace=0, emergency_lease=32, chan='field', registrar=TEAM, grace_authority='allocate'):
    return command('enroll-' + sdk, 'enroll', sdk=sdk, channel=chan, registrar=registrar, lease=lease,
                   grace=grace, emergency_lease=emergency_lease, grace_authority=grace_authority)


def bundle(key, digest, *, revision=1, at=0, sdk='deck'):
    return command(key, 'sync_bundle', sdk=sdk, revision=revision, digest=digest, at=at)


def emergency(key, at=0, sdk='deck'):
    return command(key, 'sync_emergency', sdk=sdk, at=at)


def request(key, at=1, sdk='deck', subject='jo', flag=KIT, attrs=None):
    return command(key, 'evaluate', sdk=sdk, subject=subject, flag=flag, at=at,
                   attributes={'shift': 'night'} if attrs is None else attrs)


def grant(key, issuer, rank, flag=KIT, variants=('locked', 'open'), max_duration=16):
    return command(key, 'grant', channel='field', owner=TEAM, issuer=issuer, flag=flag,
                   rank=rank, variants=list(variants), max_duration=max_duration)


def directive(key, grant_id, issuer, variant, *, at=1, start=1, end=9, flag=KIT):
    return command(key, 'issue', grant=grant_id, issuer=issuer, variant=variant,
                   at=at, start=start, end=end, flag=flag)


def withdraw(key, target, at=4, actor=TEAM):
    return command(key, 'withdraw', directive=target, actor=actor, at=at)


def initial_catalog(lab_spec=None, training_flags=None):
    return [space('lab'), space('training'), channel(),
            revision('lab', 1, {'after-hours': lab_spec if lab_spec is not None else lab()}),
            revision('training', 1, {'cleared': trained()} if training_flags is None else training_flags), seal()]


class FederationTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / 'flags.sqlite'
        self.store = None
        self.reopen()
        self.addCleanup(lambda: self.store.close())

    def reopen(self):
        if self.store is not None:
            self.store.close()
        self.store = open_store(self.db_path)

    def ok(self, *commands):
        values = [self.store.apply(c) for c in commands]
        for value in values:
            self.assertNotEqual(value['status'], 'rejected', value)
        return values[-1]

    def code(self, item, expected):
        result = self.store.apply(item)
        self.assertEqual((result['status'], result['code']), ('rejected', expected))
        return result

    def assert_result(self, item, variant, reason, *, eligible=None):
        result = self.ok(item)
        self.assertEqual((result['variant'], result['reason']), (variant, reason))
        if eligible is not None:
            self.assertEqual(result['eligible'], eligible)
        return result

    def rows(self, name):
        return self.store.read_state()[name]

    def setup_catalog(self, **kwargs):
        return self.ok(*initial_catalog(**kwargs))['digest']

    def setup_sdk(self, *, digest=None, sdk='deck', setup_emergency=True, **terms):
        digest = digest or self.setup_catalog()
        self.ok(enroll(sdk, **terms), bundle('install-' + sdk, digest, sdk=sdk))
        if setup_emergency:
            self.ok(emergency('snapshot-' + sdk, sdk=sdk))
        return digest

    def grant_two(self):
        self.ok(grant('g-ops', 'ops', 8), grant('g-safety', 'safety', 8))

    def conflict(self):
        self.grant_two()
        self.ok(directive('open-order', 'g-ops', 'ops', 'open'),
                directive('lock-order', 'g-safety', 'safety', 'locked'))

    def test_catalog_requires_independent_owner_and_consecutive_head(self):
        self.ok(space('lab'))
        self.code(revision('lab', 1, {'after-hours': lab()}, key='wrong-owner', owner='training-editor'),
                  'wrong_space_owner')
        self.code(revision('lab', 2, {'after-hours': lab()}, key='gap'), 'stale_team_revision')
        self.ok(revision('lab', 1, {'after-hours': lab()}))
        self.code(revision('lab', 1, {}, key='stale'), 'stale_team_revision')
        self.assertEqual([row['revision'] for row in self.rows('team_revisions')], [1])

    def test_manifest_strict_predicates_and_complete_allocations(self):
        self.ok(space('lab'))
        weights = {'locked': 0, 'open': 9999}
        bad = feature(rules=[rule('night', weights)])
        self.code(revision('lab', 1, {'after-hours': bad}, key='short'), 'allocation_total_mismatch')
        bad['rules'][0]['allocation'] = {'open': BASIS}
        self.code(revision('lab', 1, {'after-hours': bad}, key='missing'), 'allocation_variant_mismatch')
        bad['rules'][0]['allocation']['locked'] = 0
        bad['rules'][0]['when'] = [clause('score', 'range', low=5, high=True)]
        self.code(revision('lab', 1, {'after-hours': bad}, key='mixed'), 'invalid_integer')
        self.assertEqual(self.rows('flag_lineage'), [])

    def test_feature_epoch_is_inherited_through_retirement(self):
        self.setup_catalog()
        self.ok(revision('lab', 2, {}))
        self.code(revision('lab', 3, {'after-hours': lab()}, key='revives-epoch'), 'new_allocation_epoch_required')
        self.ok(revision('lab', 3, {'after-hours': lab(epoch=2)}))
        self.code(revision('lab', 4, {'after-hours': lab(epoch=1)}, key='regresses'), 'allocation_epoch_regression')
        self.code(revision('lab', 4, {'after-hours': lab(epoch=2, variants=('locked', 'open', 'supervised'))},
                           key='conflicts-with-existing-epoch'), 'new_allocation_epoch_required')
        self.assertEqual(next(r for r in self.rows('flag_lineage') if r['space'] == 'lab')['epoch'], 2)

    def test_bundle_rejects_missing_and_unfulfillable_prerequisites(self):
        self.ok(*initial_catalog()[:-1])
        self.code(seal(releases={'lab': 1}, key='not-present'), 'prerequisite_missing')
        self.ok(revision('training', 2, {'cleared': feature('no', 'no', ('no', 'renew'), epoch=2)}))
        self.code(seal(releases={'lab': 1, 'training': 2}, key='not-possible'), 'prerequisite_variant_missing')
        proper = self.ok(seal())
        self.assertEqual(proper['releases'], {'lab': 1, 'training': 1})
        self.assertEqual(len(self.rows('bundles')), 1)

    def test_cross_team_cycle_rejected_then_repaired_by_other_pin(self):
        self.ok(*initial_catalog()[:-1])
        self.ok(revision('training', 2, {'cleared': trained(deps={KIT: 'open'})}))
        self.code(seal(releases={'training': 2, 'lab': 1}, key='cycle'), 'prerequisite_cycle')
        self.assertEqual(self.rows('bundle_flags'), [])
        self.ok(revision('training', 3, {'cleared': trained()}), seal(releases={'lab': 1, 'training': 3}))
        self.assertTrue(self.store.audit()['verified'])

    def test_channel_fences_selection_even_after_namespace_absence(self):
        self.ok(*initial_catalog()[:3], revision('lab', 1, {'after-hours': lab(deps={})}),
                revision('training', 1, {'cleared': trained()}), revision('training', 2, {'cleared': trained()}),
                seal(releases={'lab': 1, 'training': 2}), seal(2, {'lab': 1}))
        self.code(seal(3, {'lab': 1, 'training': 1}), 'channel_release_rollback')
        self.ok(seal(3, {'lab': 1, 'training': 2}, key='restore-current'))
        self.code(seal(4, owner='lab-editor'), 'wrong_channel_owner')

    def test_same_bundle_targets_one_request_and_default_for_another(self):
        self.setup_sdk()
        first = self.assert_result(request('night'), 'open', 'assigned', eligible=True)
        second = self.assert_result(request('day', attrs={'shift': 'day'}), 'locked', 'default', eligible=True)
        self.assertEqual(first['bundle'], second['bundle'])
        self.assertEqual(first['trace'][TRAINED]['variant'], 'yes')
        self.assertEqual(len(self.rows('assignments')), 1)

    def test_typed_predicates_distinguish_boolean_integer_and_null_missing(self):
        spec = feature(deps={}, rules=[
            rule('exact', {'open': BASIS, 'locked': 0}, clause('code', 'eq', value=1)),
            rule('null', {'open': BASIS, 'locked': 0}, clause('badge', 'one_of', values=[None, 'renew'])),
        ])
        self.setup_sdk(digest=self.setup_catalog(lab_spec=spec))
        self.assert_result(request('integer', attrs={'code': 1}), 'open', 'assigned')
        self.assert_result(request('boolean', attrs={'code': True}), 'locked', 'default')
        self.assert_result(request('unknown-badge', attrs={}), 'locked', 'default')
        expect_null = self.assert_result(request('explicit-null', attrs={'badge': None}), 'open', 'assigned')
        self.assertEqual(expect_null['rule'], 'null')
        self.code(request('lists', attrs={'badge': ['renew']}), 'invalid_request_attributes')

    def test_predicate_priority_inclusive_range_and_present(self):
        rules = [rule('quota', {'open': BASIS, 'locked': 0}, clause('score', 'range', low=20, high=30),
                      clause('badge', 'present')),
                 rule('fallback', {'open': 0, 'locked': BASIS})]
        self.setup_sdk(digest=self.setup_catalog(lab_spec=feature(rules=rules)))
        for key, attrs, expected in [('low', {'score': 20, 'badge': None}, 'open'),
                                     ('high', {'score': 30, 'badge': False}, 'open'),
                                     ('wrong', {'score': 30}, 'locked'),
                                     ('beyond', {'score': 31, 'badge': 'B16'}, 'locked')]:
            self.assert_result(request(key, attrs=attrs, subject=key), expected, 'assigned')

    def test_bucket_goldens_and_exact_allocation_boundaries(self):
        self.assertEqual(bucket('field', KIT, 1, 'night', 'jo'), 5888)
        self.assertNotEqual(bucket('field', KIT, 2, 'night', 'jo'), bucket('field', KIT, 1, 'night', 'jo'))
        self.assertNotEqual(bucket('visitors', KIT, 1, 'night', 'jo'), bucket('field', KIT, 1, 'night', 'jo'))
        shares = {'open': 7500, 'locked': 2500}
        self.assertEqual([variant_at(shares, i) for i in (0, 2499, 2500, 9999)],
                         ['locked', 'locked', 'open', 'open'])
        self.assertEqual(sum(variant_at(shares, i) == 'open' for i in range(BASIS)), 7500)

    def test_pinned_graph_stays_old_until_current_bundle_installed(self):
        self.setup_sdk()
        self.assert_result(request('before'), 'open', 'assigned')
        self.ok(revision('training', 2, {'cleared': trained('no')}))
        self.assert_result(request('team-only', at=2), 'open', 'sticky_assignment')
        new = self.ok(seal(2, {'lab': 1, 'training': 2}))['digest']
        self.assert_result(request('channel-only', at=3), 'open', 'sticky_assignment')
        self.reopen()
        self.ok(bundle('adopt', new, revision=2, at=4))
        verdict = self.assert_result(request('adopted', at=4), 'locked', 'prerequisite_blocked', eligible=False)
        self.assertEqual(verdict['trace'][TRAINED]['revision'], 2)
        self.assertEqual(verdict['prerequisites'], [dict(flag=TRAINED, required='yes', actual='no', satisfied=False)])
        self.assertEqual(len(self.rows('assignments')), 1)
        self.assertTrue(self.store.audit()['verified'])

    def test_shared_dependency_is_resolved_and_allocated_once(self):
        leaf = trained(rules=[rule('roster', {'yes': BASIS, 'no': 0})])
        middle = trained(deps={TRAINED: 'yes'})
        spec = lab(deps={TRAINED: 'yes', SCORE: 'yes'})
        self.setup_sdk(digest=self.setup_catalog(lab_spec=spec, training_flags={'cleared': leaf, 'scored': middle}))
        result = self.assert_result(request('diamond'), 'open', 'assigned')
        self.assertEqual(set(result['trace']), {KIT, SCORE, TRAINED})
        self.assertEqual(sorted(r['flag'] for r in self.rows('assignment_events')), [KIT, TRAINED])

    def test_stickiness_survives_reweight_but_epoch_change_reallocates(self):
        self.setup_sdk()
        self.assert_result(request('jo-before'), 'open', 'assigned')
        self.ok(revision('lab', 2, {'after-hours': lab(open_weight=0)}))
        digest2 = self.ok(seal(2, {'lab': 2, 'training': 1}))['digest']
        self.ok(bundle('install-2', digest2, revision=2, at=2))
        self.reopen()
        self.assert_result(request('jo-after', at=3), 'open', 'sticky_assignment')
        self.assert_result(request('fay-after', at=3, subject='fay'), 'locked', 'assigned')
        self.ok(revision('lab', 3, {'after-hours': lab(epoch=2, open_weight=0)}))
        digest3 = self.ok(seal(3, {'lab': 3, 'training': 1}))['digest']
        self.ok(bundle('install-3', digest3, revision=3, at=4))
        self.assert_result(request('jo-new-epoch', at=5), 'locked', 'assigned')
        change = next(row for row in self.rows('assignment_events') if row['command'] == 'jo-new-epoch')
        self.assertEqual((change['prior_epoch'], change['prior_variant'], change['epoch']), (1, 'open', 2))
        self.assertTrue(self.store.audit()['verified'])

    def test_rule_and_sdk_namespaces_keep_assignments_separate(self):
        safe = {'open': 0, 'locked': BASIS}
        open_ = {'open': BASIS, 'locked': 0}
        spec = feature(rules=[rule('factory', safe, clause('site', 'eq', value='F')), rule('shed', open_)])
        digest = self.setup_sdk(digest=self.setup_catalog(lab_spec=spec))
        self.setup_sdk(digest=digest, sdk='other-device')
        self.assert_result(request('factory', attrs={'site': 'F'}), 'locked', 'assigned')
        self.assert_result(request('shed', attrs={'site': 'S'}), 'open', 'assigned')
        self.assert_result(request('return', attrs={'site': 'F'}), 'locked', 'sticky_assignment')
        self.assert_result(request('other', sdk='other-device', attrs={'site': 'F'}), 'locked', 'assigned')
        self.assertEqual(len(self.rows('assignments')), 3)

    def test_enrollment_and_integrity_failures_do_not_touch_old_replica(self):
        digest = self.setup_sdk()
        self.code(enroll('rogue', registrar='lab-editor'), 'sdk_enrollment_not_authorized')
        self.code(bundle('mismatch', '0' * 64, at=1), 'bundle_digest_mismatch')
        self.assert_result(request('old', at=1), 'open', 'assigned')
        self.assertEqual(len(self.rows('sdk_bundle_installs')), 1)
        self.ok(bundle('renew', digest, at=2))
        self.assertEqual(len(self.rows('sdk_bundle_installs')), 2)

    def test_corrupted_catalog_cannot_be_installed_and_offline_replica_survives(self):
        digest = self.setup_sdk()
        previous = self.store.db.execute('SELECT spec FROM bundle_flags WHERE ref=?', (KIT,)).fetchone()[0]
        self.store.db.execute('UPDATE bundle_flags SET spec=? WHERE ref=?', (json.dumps(feature()), KIT))
        self.code(bundle('corrupt', digest, at=1), 'bundle_content_mismatch')
        self.assert_result(request('replica', at=1), 'open', 'assigned')
        self.assertIn('bundle_flags', self.store.audit()['changed'])
        self.store.db.execute('UPDATE bundle_flags SET spec=? WHERE ref=?', (previous, KIT))
        self.ok(bundle('retry', digest, at=1))
        self.assert_result(request('healthy-install', at=1), 'open', 'sticky_assignment')
        self.assertIn('command_log', self.store.audit()['changed'])

    def test_sdk_cannot_renew_previous_bundle_after_new_channel_head(self):
        first = self.setup_sdk(lease=3)
        self.ok(seal(2))
        self.code(bundle('old-renew', first, at=2), 'bundle_not_current')
        self.assert_result(request('expired', at=3), 'locked', 'bundle_expired', eligible=False)

    def test_empty_cache_and_missing_flag_have_explicit_unavailable_result(self):
        self.setup_catalog()
        self.ok(enroll())
        self.assert_result(request('no-bundle', at=1), None, 'bundle_absent', eligible=False)
        digest = self.rows('bundles')[0]['digest']
        self.ok(bundle('base', digest, at=1))
        self.assert_result(request('no-snapshot', at=1), 'locked', 'emergency_snapshot_absent', eligible=False)
        self.ok(emergency('snap', at=1))
        self.assert_result(request('absent', at=1, flag='lab/not-here'), None, 'flag_absent', eligible=False)
        self.assertEqual(self.rows('assignments'), [])

    def test_authorized_strict_and_grace_routes_change_access_on_same_input(self):
        digest = self.setup_catalog()
        self.setup_sdk(digest=digest, sdk='strict', lease=4, grace=0, emergency_lease=11)
        self.setup_sdk(digest=digest, sdk='grace', lease=4, grace=3, emergency_lease=11)
        strict = self.assert_result(request('expired-strict', at=4, sdk='strict'), 'locked', 'bundle_expired')
        grace = self.assert_result(request('grace-grants', at=4, sdk='grace'), 'open', 'assigned')
        self.assertEqual((strict['lease_state'], grace['lease_state']), ('expired', 'grace'))
        self.assertEqual(strict['bundle'], grace['bundle'])
        self.assert_result(request('expired-grace', at=7, sdk='grace'), 'locked', 'bundle_expired')
        self.assertEqual({r['sdk'] for r in self.rows('assignments')}, {'grace'})

    def test_retention_and_allocation_authority_differ_without_changing_expiry(self):
        digest = self.setup_catalog()
        for sdk, authority in [('continuity', 'retain'), ('extended', 'allocate')]:
            self.setup_sdk(digest=digest, sdk=sdk, lease=4, grace=3, grace_authority=authority)
            self.assert_result(request(f'initial-{sdk}', at=3, sdk=sdk), 'open', 'assigned')
            self.assert_result(request(f'retained-{sdk}', at=4, sdk=sdk), 'open', 'sticky_assignment')
        self.reopen()
        no_new = self.assert_result(request('no-new', at=5, sdk='continuity', subject='fay'),
                                    'locked', 'continuity_assignment_absent', eligible=False)
        extended = self.assert_result(request('new', at=5, sdk='extended', subject='fay'),
                                      'open', 'assigned', eligible=True)
        self.assertEqual((no_new['lease_state'], no_new['bundle'], no_new['emergency_generation']),
                         (extended['lease_state'], extended['bundle'], extended['emergency_generation']))
        self.assertEqual({row['sdk'] for row in self.rows('assignments') if row['subject'] == 'fay'}, {'extended'})
        self.ok(bundle('reconnected', digest, at=6, sdk='continuity'))
        self.assert_result(request('after-renewal', at=6, sdk='continuity', subject='fay'), 'open', 'assigned')
        self.assertTrue(self.store.audit()['verified'])

    def test_retention_only_does_not_allow_a_new_dependency_assignment(self):
        spec = trained(default='no', rules=[rule('crew', {'yes': BASIS, 'no': 0})])
        digest = self.setup_catalog(training_flags={'cleared': spec})
        self.setup_sdk(digest=digest, lease=4, grace=3, grace_authority='retain')
        result = self.assert_result(request('unseen-roster', at=4), 'locked', 'prerequisite_blocked')
        self.assertEqual(result['trace'][TRAINED]['reason'], 'continuity_assignment_absent')
        self.assertEqual(self.rows('assignments'), [])
        self.ok(bundle('renew-crew', digest, at=5))
        self.assert_result(request('seen-roster', at=5), 'open', 'assigned')
        self.assertEqual({row['flag'] for row in self.rows('assignments')}, {KIT,TRAINED})

    def test_emergency_freshness_independently_limits_grace_and_recovers(self):
        self.setup_sdk(lease=3, grace=8, emergency_lease=4)
        self.assert_result(request('first', at=3), 'open', 'assigned')
        result = self.assert_result(request('stale-authority', at=4), 'locked', 'emergency_snapshot_expired')
        self.assertEqual(result['lease_state'], 'grace')
        self.reopen()
        self.ok(emergency('snap-new', at=5))
        self.assert_result(request('grace-back', at=5), 'open', 'sticky_assignment')
        self.code(request('rewind', at=4), 'sdk_clock_regression')
        self.assertTrue(self.store.audit()['verified'])

    def test_emergency_delegation_is_scoped_and_time_bounded(self):
        self.setup_catalog()
        self.ok(grant('g-ops', 'ops', 9, max_duration=3, variants=('locked',)))
        self.code(directive('wrong-token', 'g-ops', 'safety', 'locked', end=3), 'wrong_grant_scope')
        self.code(directive('wrong-feature', 'g-ops', 'ops', 'locked', end=3, flag=TRAINED), 'wrong_grant_scope')
        self.code(directive('wrong-variant', 'g-ops', 'ops', 'open', end=3), 'grant_limit_exceeded')
        self.code(directive('overlong', 'g-ops', 'ops', 'locked', end=5), 'grant_limit_exceeded')
        okay = self.ok(directive('bounded', 'g-ops', 'ops', 'locked', end=4))
        self.assertEqual(okay['generation'], 1)
        self.assertEqual(len(self.rows('directives')), 1)

    def test_equal_rank_disagreement_safe_and_independent_withdrawal(self):
        self.setup_sdk()
        self.assert_result(request('existing'), 'open', 'assigned')
        self.conflict()
        self.assert_result(request('still-offline', at=2), 'open', 'sticky_assignment')
        self.ok(emergency('fetch-conflict', at=2))
        conflict = self.assert_result(request('conflicted', at=2), 'locked', 'override_conflict', eligible=False)
        self.assertEqual(conflict['override']['winners'], ['lock-order', 'open-order'])
        self.code(withdraw('wrong-withdrawal', 'lock-order', actor='ops'), 'withdrawal_not_authorized')
        self.ok(withdraw('withdraw-lock', 'lock-order', at=4))
        self.reopen()
        self.assert_result(request('still-conflicted', at=4), 'locked', 'override_conflict')
        self.ok(emergency('fetch-fixed', at=4))
        self.assert_result(request('allowed', at=4), 'open', 'emergency_override')
        self.assert_result(request('expired-orders', at=9), 'open', 'sticky_assignment')
        self.assertEqual(len(self.rows('assignment_events')), 1)
        self.assertTrue(self.store.audit()['verified'])

    def test_different_rank_selects_top_without_writing_assignment(self):
        self.setup_sdk()
        self.ok(grant('high', 'ops', 9), grant('low', 'safety', 1),
                directive('high-open', 'high', 'ops', 'open'),
                directive('low-lock', 'low', 'safety', 'locked'), emergency('fetch', at=2))
        verdict = self.assert_result(request('override', at=2), 'open', 'emergency_override')
        self.assertEqual(verdict['override'], dict(rank=9, winners=['high-open'], suppressed=['low-lock']))
        self.assertEqual(self.rows('assignments'), [])

    def test_equal_rank_agreement_combines_evidence_without_conflict(self):
        self.setup_sdk()
        self.grant_two()
        self.ok(directive('a', 'g-safety', 'safety', 'locked'), directive('b', 'g-ops', 'ops', 'locked'),
                emergency('fetch', at=1))
        verdict = self.assert_result(request('agree', at=1), 'locked', 'emergency_override', eligible=True)
        self.assertEqual(verdict['override']['winners'], ['a', 'b'])

    def test_snapshot_honors_scheduled_start_and_exclusive_end(self):
        self.setup_sdk()
        self.ok(grant('g', 'ops', 9), directive('scheduled', 'g', 'ops', 'locked', start=4, end=7),
                emergency('fetch', at=2))
        self.assert_result(request('before-window', at=3), 'open', 'assigned')
        self.assert_result(request('start-window', at=4), 'locked', 'emergency_override')
        self.assert_result(request('in-window', at=6), 'locked', 'emergency_override')
        self.assert_result(request('end-window', at=7), 'open', 'sticky_assignment')
        self.code(directive('backdate', 'g', 'ops', 'locked', at=1, start=7), 'emergency_clock_regression')
        self.code(emergency('old-snapshot', at=6), 'sdk_clock_regression')

    def test_snapshot_of_withdrawn_future_directive_never_activates_it(self):
        self.setup_sdk()
        self.ok(grant('g', 'ops', 9), directive('scheduled', 'g', 'ops', 'locked', start=6, end=10),
                withdraw('withdraw-future', 'scheduled', at=2), emergency('fetch', at=2))
        self.assert_result(request('was-planned', at=6), 'open', 'assigned')

    def test_new_emergency_variant_incompatible_with_old_sdk_falls_safe(self):
        self.setup_sdk()
        self.ok(revision('lab', 2, {'after-hours': lab(epoch=2, variants=('locked', 'open', 'supervised'))}))
        new = self.ok(seal(2, {'lab': 2, 'training': 1}))['digest']
        self.ok(grant('g-new', 'ops', 9, variants=('supervised',)),
                directive('only-new', 'g-new', 'ops', 'supervised'), emergency('fetch', at=2))
        self.assert_result(request('unsupported', at=2), 'locked', 'override_incompatible', eligible=False)
        self.assertEqual(self.rows('assignments'), [])
        self.ok(bundle('new', new, revision=2, at=3))
        self.assert_result(request('supported', at=3), 'supervised', 'emergency_override', eligible=True)
        self.assertTrue(self.store.audit()['verified'])

    def test_conflicting_prerequisite_blocks_child_even_if_its_safe_variant_matches(self):
        digest = self.setup_catalog(lab_spec=lab(deps={TRAINED: 'no'}), training_flags={'cleared': trained('no')})
        self.setup_sdk(digest=digest)
        self.assert_result(request('before'), 'open', 'assigned')
        self.ok(grant('g-child', 'ops', 20), grant('g-up-a', 'ops', 3, TRAINED, ('no', 'yes')),
                grant('g-up-b', 'safety', 3, TRAINED, ('no', 'yes')),
                directive('force-child', 'g-child', 'ops', 'open'),
                directive('force-no', 'g-up-a', 'ops', 'no', flag=TRAINED),
                directive('force-yes', 'g-up-b', 'safety', 'yes', flag=TRAINED), emergency('fetch', at=2))
        blocked = self.assert_result(request('uncertain-upstream', at=2), 'locked', 'prerequisite_blocked')
        self.assertEqual(blocked['trace'][TRAINED]['variant'], 'no')
        self.assertFalse(blocked['prerequisites'][0]['satisfied'])
        self.assertNotIn('override', blocked)
        self.ok(withdraw('correct-upstream', 'force-yes', at=3), emergency('fetch-2', at=3))
        self.assert_result(request('certain-upstream', at=3), 'open', 'emergency_override')
        self.assertTrue(self.store.audit()['verified'])

    def test_emergency_result_does_not_poison_new_or_existing_assignment(self):
        self.setup_sdk()
        self.assert_result(request('jo-first'), 'open', 'assigned')
        self.ok(grant('restrict', 'safety', 20), directive('forbid', 'restrict', 'safety', 'locked'),
                emergency('fetch-forbid', at=2))
        self.assert_result(request('jo-emergency', at=2), 'locked', 'emergency_override')
        self.assert_result(request('fay-emergency', at=2, subject='fay'), 'locked', 'emergency_override')
        self.assertEqual(len(self.rows('assignments')), 1)
        self.assert_result(request('jo-again', at=9), 'open', 'sticky_assignment')
        self.assert_result(request('fay-again', at=9, subject='fay'), 'open', 'assigned')

    def test_equivalent_conflict_regardless_of_directive_arrival_order(self):
        order = [directive('lock-order', 'g-safety', 'safety', 'locked'),
                 directive('open-order', 'g-ops', 'ops', 'open')]
        outcomes = []
        for commands in itertools.permutations(order):
            with closing(open_store(':memory:')) as desk:
                catalog = [desk.apply(x) for x in initial_catalog()]
                for item in (enroll(), bundle('bundle-install', catalog[-1]['digest']),
                             grant('g-ops', 'ops', 8), grant('g-safety', 'safety', 8), *commands,
                             emergency('snap', at=2)):
                    self.assertNotEqual(desk.apply(item)['status'], 'rejected')
                outcomes.append(desk.apply(request('result', at=2)))
        self.assertEqual(*outcomes)
        self.assertEqual(outcomes[0]['reason'], 'override_conflict')

    def test_atomic_evaluation_recovers_after_interruption(self):
        self.setup_sdk()
        before = self.store.read_state()
        raw = ' ' + json.dumps(request('new-assign', at=6)) + '\r\n'
        with self.assertRaisesRegex(RuntimeError, 'interruption'):
            self.store.apply_raw(raw, crash=True)
        self.reopen()
        self.assertEqual(before, self.store.read_state())
        done = self.store.apply_raw(raw)
        self.assertEqual(done['reason'], 'assigned')
        self.assertEqual(done, self.store.apply(request('new-assign', at=6)))
        row = next(row for row in self.rows('command_log') if row['id'] == 'new-assign')
        self.assertEqual(row['raw'], raw)
        with self.assertRaises(RuleError):
            self.store.apply(request('new-assign', at=7))
        self.assertTrue(self.store.audit()['verified'])

    def test_interrupted_sync_rolls_back_emergency_clock_and_local_snapshot(self):
        self.setup_sdk()
        before = self.store.read_state()
        with self.assertRaisesRegex(RuntimeError, 'interruption'):
            self.store.apply(emergency('would-seal-9', at=9), crash=True)
        self.reopen()
        self.assertEqual(before, self.store.read_state())
        self.ok(grant('g', 'ops', 4), directive('allowed-at-3', 'g', 'ops', 'locked', at=3, start=3),
                emergency('would-seal-9', at=9))
        self.assert_result(request('after-order-ended', at=9), 'open', 'assigned')
        self.assertTrue(self.store.audit()['verified'])

    def test_concurrent_same_subject_only_allocates_once(self):
        self.setup_sdk()
        barrier = Barrier(2)

        def record(key):
            with closing(open_store(self.db_path)) as desk:
                barrier.wait(timeout=5)
                return desk.apply(request(key))

        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(record, 'first')
            second = pool.submit(record, 'second')
            reasons = {first.result()['reason'], second.result()['reason']}
        self.assertEqual(reasons, {'assigned', 'sticky_assignment'})
        self.assertEqual(len(self.rows('assignment_events')), 1)
        self.assertTrue(self.store.audit()['verified'])

    def test_independent_fixtures_and_separate_process_replay(self):
        for group in GROUPS:
            for flavor in ('normal', 'failure'):
                with self.subTest(group=group, flavor=flavor), closing(open_store(self.db_path.parent / f'{group}-{flavor}.sqlite')) as desk:
                    desk.load(FIXTURES / f'{group}-setup.jsonl')
                    values = desk.load(FIXTURES / f'{group}-{flavor}.jsonl', GROUPS[group])
                    self.assertEqual(any(x['status'] == 'rejected' for x in values), flavor == 'failure')
                    self.assertTrue(desk.audit()['verified'])
        db = self.db_path.parent / 'external.sqlite'
        self.assertFalse(db.exists())
        base = [sys.executable, '-B', '-m', 'flagfederation', '--db', str(db)]
        demo = subprocess.run([*base, 'demo'], check=True, capture_output=True, text=True)
        self.assertIn('override_conflict', demo.stdout)
        audit = subprocess.run([*base, 'audit'], check=True, capture_output=True, text=True)
        self.assertTrue(json.loads(audit.stdout)['verified'])


if __name__ == '__main__':
    unittest.main()
