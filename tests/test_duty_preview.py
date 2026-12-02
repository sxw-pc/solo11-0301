"""Acceptance tests for the local duty approval preview (值班审批预告).

The night-shift batch has two terminals on one channel:

* ``dev-a`` runs bundle revision 1, whose variant set is only
  ``["locked", "open"]`` and therefore cannot execute the temporary variant
  ``temp`` that the proposed emergency opening directive targets.  An
  emergency-only re-sync refreshes the snapshot but never changes the bundle
  variant set; only a legal ``sync_bundle`` to revision 2 enables it.
* ``dev-b`` already runs bundle revision 2 (which knows ``temp``), but carries
  a terminal-local vigilance lock of the same rank as the proposed directive,
  valid over ``[1, 8)``.  The exclusive end at tick 8 means the same-rank
  conflict is gone at tick 8 and the post-boundary window is judged on its own.

The duty officer can therefore sign a phased plan (B opens after tick 8, A
makes up its opening after a legal sync) or one joint all-open window, which
cannot promise either terminal while A is still on the old bundle.  After
confirmation the original preview evidence and signed windows are frozen;
later syncs and newly joined authorized directives are judged by a separate
check without rewriting the promise.
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from flagfederation import cache, open_store

KIT = 'lab/after-hours'
TRAINED = 'training/cleared'
TEMP = 'temp'


def command(key, op, **args):
    return {'id': key, 'op': op, 'args': args}


def clause(key, op, **args):
    return dict(key=key, op=op, **args)


def rule(name, weight, *when):
    return dict(id=name, when=list(when), allocation=weight)


def feature(**overrides):
    spec = dict(safe='locked', default='locked', variants=['locked', 'open'], epoch=1,
                prerequisites={}, rules=[])
    spec.update(overrides)
    return spec


def build_night_batch(store):
    """Catalog v1 (locked/open) -> enroll A/B -> A installs v1 -> publish v2
    (adds the temporary variant) -> B installs v2 -> grant rank 8 and B's
    local vigilance lock ending exclusively at tick 8."""
    def ok(item):
        result = store.apply(item)
        assert result['status'] != 'rejected', result
        return result

    ok(command('space-lab', 'space', name='lab', owner='lab-editor'))
    ok(command('space-training', 'space', name='training', owner='training-editor'))
    ok(command('channel-field', 'channel', name='field', owner='access-board'))
    lab_v1 = feature(
        prerequisites={TRAINED: 'yes'},
        rules=[rule('night', {'locked': 0, 'open': 10000},
                    clause('shift', 'eq', value='night'))])
    ok(command('lab-r1', 'revise', space='lab', owner='lab-editor', expect=0, revision=1,
               flags={'after-hours': lab_v1}))
    ok(command('training-r1', 'revise', space='training', owner='training-editor', expect=0,
               revision=1, flags={'cleared': feature(safe='no', default='yes',
                                                    variants=['no', 'yes'])}))
    digest1 = ok(command('seal-b1', 'seal', channel='field', owner='access-board', expect=0,
                         revision=1, releases={'lab': 1, 'training': 1}))['digest']

    for sdk in ('dev-a', 'dev-b'):
        ok(command('enroll-' + sdk, 'enroll', sdk=sdk, channel='field',
                   registrar='access-board', lease=100, grace=0, emergency_lease=64))
    # A installs the old bundle while the channel head is still revision 1.
    ok(command('bundle-dev-a', 'sync_bundle', sdk='dev-a', revision=1, digest=digest1, at=0))
    ok(command('snapshot-a0', 'sync_emergency', sdk='dev-a', at=0))
    ok(command('snapshot-b0', 'sync_emergency', sdk='dev-b', at=0))

    # The temporary variant is published in lab revision 2 and sealed as b2.
    lab_v2 = feature(
        variants=['locked', 'open', TEMP], epoch=2, prerequisites={TRAINED: 'yes'},
        rules=[rule('night', {'locked': 0, 'open': 0, TEMP: 10000},
                    clause('shift', 'eq', value='night'))])
    ok(command('lab-r2', 'revise', space='lab', owner='lab-editor', expect=1, revision=2,
               flags={'after-hours': lab_v2}))
    digest2 = ok(command('seal-b2', 'seal', channel='field', owner='access-board', expect=1,
                        revision=2, releases={'lab': 2, 'training': 1}))['digest']
    # B legally adopts the new bundle; A's pointer stays on revision 1.
    ok(command('bundle-dev-b', 'sync_bundle', sdk='dev-b', revision=2, digest=digest2, at=1))

    ok(command('grant-temp', 'grant', channel='field', owner='access-board', issuer='ops',
               flag=KIT, rank=8, variants=['locked', 'open', TEMP], max_duration=32))
    ok(command('lock-b-vigil', 'install_local_lock', sdk='dev-b', flag=KIT, variant='locked',
               rank=8, start=1, end=8, at=1, actor='night-watch'))
    return {'digest1': digest1, 'digest2': digest2}


class DutyPreviewTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_path = Path(self.temp.name) / 'preview.sqlite'
        self.store = None
        self.reopen()
        self.addCleanup(lambda: self.store.close())

    def reopen(self):
        if self.store is not None:
            self.store.close()
        self.store = open_store(self.db_path)

    def ok(self, item):
        result = self.store.apply(item)
        self.assertNotEqual(result['status'], 'rejected', result)
        return result

    def rejected(self, item, code):
        result = self.store.apply(item)
        self.assertEqual((result['status'], result['code']), ('rejected', code), result)
        return result

    def preview_devices(self, result):
        return {device['sdk']: device for device in result['devices']}

    def commitment_map(self, result):
        return {item['sdk']: item for item in result['commitments']}

    def frozen_forecast_text(self, preview_id):
        return self.store.db.execute('SELECT forecast FROM duty_previews WHERE id=?',
                                     (preview_id,)).fetchone()[0]

    def commitment_rows(self, preview_id):
        return [tuple(row) for row in self.store.db.execute(
            'SELECT id,command,preview,mode,sdk,flag,variant,start,end,duty,seq,'
            'initial_fulfillable,initial_reason,evidence FROM duty_commitments '
            'WHERE preview=? ORDER BY seq', (preview_id,))]

    def test_phased_opening_b_after_boundary_a_after_legal_sync(self):
        ctx = build_night_batch(self.store)

        preview = self.ok(command('pv-phased', 'preview', flag=KIT, variant=TEMP, rank=8,
                                   start=1, end=16, sdks=['dev-a', 'dev-b'], at=1))
        self.assertEqual(preview['status'], 'preview_ready')
        devices = self.preview_devices(preview)

        # A: old installed variant set cannot execute the temporary target.
        a = devices['dev-a']
        self.assertEqual(a['observation']['bundle_revision'], 1)
        self.assertEqual(a['variants'], ['locked', 'open'])
        self.assertFalse(a['fulfillable'])
        self.assertEqual(a['windows'], [])
        self.assertEqual(a['blocked'], [{'start': 1, 'end': 16, 'reason': 'override_incompatible'}])
        self.assertEqual(a['segments'][0]['reason'], 'override_incompatible')

        # B: same-rank local lock blocks [1,8); the exclusive end at 8 frees [8,16).
        b = devices['dev-b']
        self.assertEqual(b['observation']['bundle_revision'], 2)
        self.assertEqual(b['variants'], ['locked', 'open', TEMP])
        self.assertFalse(b['fulfillable'])
        self.assertEqual(b['blocked'], [{'start': 1, 'end': 8, 'reason': 'override_conflict'}])
        self.assertEqual(b['windows'], [{'start': 8, 'end': 16, 'variant': TEMP,
                                         'reason': 'emergency_override'}])
        conflict_segment, open_segment = b['segments']
        self.assertEqual((conflict_segment['start'], conflict_segment['end']), (1, 8))
        self.assertEqual(conflict_segment['reason'], 'override_conflict')
        self.assertEqual(set(conflict_segment['winners']), {'lock-b-vigil', 'pv-phased'})
        self.assertEqual((open_segment['start'], open_segment['end']), (8, 16))
        self.assertEqual(open_segment['reason'], 'emergency_override')
        self.assertEqual(open_segment['winners'], ['pv-phased'])

        # The batch cannot be jointly promised over the whole proposed span.
        self.assertFalse(preview['joint']['fulfillable'])
        self.assertEqual(preview['joint']['windows'], [])
        blocking = {(item['sdk'], item['reason']) for item in preview['joint']['blocking']}
        self.assertIn(('dev-a', 'override_incompatible'), blocking)
        self.assertIn(('dev-b', 'override_conflict'), blocking)

        # Duty confirms the phased plan: B opens right after the lock boundary,
        # A signs a later make-up window that is still pending its bundle sync.
        confirmed = self.ok(command(
            'cf-phased', 'confirm_preview', preview='pv-phased', duty='night-duty',
            mode='phased', windows=[{'sdk': 'dev-b', 'start': 8, 'end': 16},
                                    {'sdk': 'dev-a', 'start': 10, 'end': 16}]))
        commitments = self.commitment_map(confirmed)
        self.assertTrue(commitments['dev-b']['initial_fulfillable'])
        self.assertIsNone(commitments['dev-b']['initial_reason'])
        self.assertFalse(commitments['dev-a']['initial_fulfillable'])
        self.assertEqual(commitments['dev-a']['initial_reason'], 'override_incompatible')

        frozen_forecast = self.frozen_forecast_text('pv-phased')
        frozen_commitments = self.commitment_rows('pv-phased')

        # The real authorized directive is issued and both terminals sync the
        # emergency replica (A even syncs twice); this never touches A's bundle.
        self.ok(command('issue-temp-order', 'issue', grant='grant-temp', issuer='ops',
                         flag=KIT, variant=TEMP, at=1, start=1, end=16))
        self.ok(command('snapshot-a-2', 'sync_emergency', sdk='dev-a', at=2))
        self.ok(command('snapshot-b-2', 'sync_emergency', sdk='dev-b', at=2))
        self.ok(command('snapshot-a-3', 'sync_emergency', sdk='dev-a', at=3))

        self.assertEqual(
            self.store.db.execute("SELECT bundle_install FROM sdk_devices WHERE id='dev-a'")
            .fetchone()[0], 'bundle-dev-a')
        a_spec = cache.features_at(self.store.db, 'bundle-dev-a')[KIT][1]
        self.assertEqual(a_spec['variants'], ['locked', 'open'])

        checked = self.ok(command('check-after-emergency-sync', 'check_preview',
                                  preview='pv-phased', at=3))
        verdicts = self.commitment_map(checked)
        self.assertTrue(verdicts['dev-b']['redeemable'])
        self.assertEqual(verdicts['dev-b']['reason'], 'emergency_override')
        self.assertFalse(verdicts['dev-a']['redeemable'])
        self.assertEqual(verdicts['dev-a']['reason'], 'override_incompatible')
        self.assertEqual(verdicts['dev-a']['observations']['bundle_revision'], 1)
        change_kinds_a = {change['kind'] for change in verdicts['dev-a']['changes']}
        self.assertIn('emergency_sync', change_kinds_a)
        self.assertIn('directive_joined', change_kinds_a)
        self.assertTrue(any(c['directive'] == 'issue-temp-order'
                            for c in verdicts['dev-a']['changes']
                            if c['kind'] == 'directive_joined'))
        self.assertFalse(checked['all_redeemable'])

        # Live evaluation proves the exclusive tick-8 boundary on B and the
        # old-variant safety recovery on A after emergency-only sync.
        b_before = self.store.apply(command('eval-b-at-7', 'evaluate', sdk='dev-b',
                                           subject='jo', flag=KIT, at=7,
                                           attributes={'shift': 'night'}))
        self.assertEqual((b_before['variant'], b_before['reason'], b_before['eligible']),
                         ('locked', 'override_conflict', False))
        self.assertEqual(set(b_before['override']['winners']),
                         {'issue-temp-order', 'lock-b-vigil'})
        b_at_boundary = self.store.apply(command('eval-b-at-8', 'evaluate', sdk='dev-b',
                                                  subject='jo', flag=KIT, at=8,
                                                  attributes={'shift': 'night'}))
        self.assertEqual((b_at_boundary['variant'], b_at_boundary['reason'],
                          b_at_boundary['eligible']), (TEMP, 'emergency_override', True))
        a_emergency_only = self.store.apply(command('eval-a-at-5', 'evaluate', sdk='dev-a',
                                                     subject='jo', flag=KIT, at=5,
                                                     attributes={'shift': 'night'}))
        self.assertEqual((a_emergency_only['variant'], a_emergency_only['reason'],
                          a_emergency_only['eligible']),
                         ('locked', 'override_incompatible', False))

        # A's legal bundle sync to revision 2 is the only thing that enables it.
        self.ok(command('bundle-a-v2', 'sync_bundle', sdk='dev-a', revision=2,
                        digest=ctx['digest2'], at=10))
        self.ok(command('snapshot-a-10', 'sync_emergency', sdk='dev-a', at=10))
        rechecked = self.ok(command('check-after-a-bundle', 'check_preview',
                                   preview='pv-phased', at=10))
        later = self.commitment_map(rechecked)
        self.assertTrue(later['dev-b']['redeemable'])
        self.assertTrue(later['dev-a']['redeemable'])
        self.assertEqual(later['dev-a']['reason'], 'emergency_override')
        self.assertEqual(later['dev-a']['observations']['bundle_revision'], 2)
        self.assertIn('bundle_sync', {c['kind'] for c in later['dev-a']['changes']})
        self.assertTrue(rechecked['all_redeemable'])

        a_makeup = self.store.apply(command('eval-a-makeup', 'evaluate', sdk='dev-a',
                                           subject='jo', flag=KIT, at=12,
                                           attributes={'shift': 'night'}))
        self.assertEqual((a_makeup['variant'], a_makeup['reason'], a_makeup['eligible']),
                         (TEMP, 'emergency_override', True))

        # The original preview evidence and signed windows are preserved; only
        # new duty_checks rows were added after confirmation.
        self.assertEqual(self.frozen_forecast_text('pv-phased'), frozen_forecast)
        self.assertEqual(self.commitment_rows('pv-phased'), frozen_commitments)
        self.assertEqual(len(self.rows('duty_checks')), 2)
        self.assertTrue(self.store.audit()['verified'])

    def test_joint_all_open_window_cannot_cover_batch_before_a_syncs(self):
        build_night_batch(self.store)

        full = self.ok(command('pv-joint-full', 'preview', flag=KIT, variant=TEMP, rank=8,
                               start=1, end=16, sdks=['dev-a', 'dev-b']))
        self.assertFalse(full['joint']['fulfillable'])
        self.assertEqual(full['joint']['windows'], [])

        # Even a window starting after B's lock boundary is not jointly
        # promiseable while A's installed bundle lacks the temporary variant.
        late = self.ok(command('pv-joint-late', 'preview', flag=KIT, variant=TEMP, rank=8,
                               start=8, end=16, sdks=['dev-a', 'dev-b']))
        self.assertFalse(late['joint']['fulfillable'])
        self.assertEqual(late['joint']['windows'], [])
        late_blocking = {(item['sdk'], item['start'], item['end'], item['reason'])
                         for item in late['joint']['blocking']}
        self.assertIn(('dev-a', 8, 16, 'override_incompatible'), late_blocking)
        # B's post-boundary segment itself is clean.
        self.assertEqual(self.preview_devices(late)['dev-b']['windows'],
                         [{'start': 8, 'end': 16, 'variant': TEMP,
                           'reason': 'emergency_override'}])

        confirmed = self.ok(command('cf-joint', 'confirm_preview', preview='pv-joint-late',
                                    duty='duty-night', mode='joint',
                                    window={'start': 8, 'end': 16}))
        self.assertEqual(confirmed['mode'], 'joint')
        joint = self.commitment_map(confirmed)
        self.assertEqual(set(joint), {'dev-a', 'dev-b'})
        self.assertTrue(joint['dev-b']['initial_fulfillable'])
        self.assertFalse(joint['dev-a']['initial_fulfillable'])
        self.assertFalse(confirmed['all_initial_fulfillable'])
        frozen_commitments = self.commitment_rows('pv-joint-late')

        # Emergency-only sync leaves A unsupported.
        self.ok(command('snapshot-a-j3', 'sync_emergency', sdk='dev-a', at=3))
        checked = self.ok(command('ck-joint-1', 'check_preview', preview='pv-joint-late', at=3))
        verdicts = self.commitment_map(checked)
        self.assertTrue(verdicts['dev-b']['redeemable'])
        self.assertFalse(verdicts['dev-a']['redeemable'])
        self.assertEqual(verdicts['dev-a']['reason'], 'override_incompatible')
        self.assertEqual(verdicts['dev-a']['observations']['bundle_revision'], 1)
        self.assertFalse(checked['all_redeemable'])

        # Legal bundle sync + emergency sync makes the original joint window
        # redeemable for both terminals without rewriting the signed window.
        digest2 = self.store.db.execute(
            "SELECT digest FROM bundles WHERE channel='field' AND revision=2").fetchone()[0]
        self.ok(command('bundle-a-j2', 'sync_bundle', sdk='dev-a', revision=2, digest=digest2,
                        at=10))
        self.ok(command('snapshot-a-j10', 'sync_emergency', sdk='dev-a', at=10))
        rechecked = self.ok(command('ck-joint-2', 'check_preview', preview='pv-joint-late', at=10))
        later = self.commitment_map(rechecked)
        self.assertTrue(later['dev-a']['redeemable'])
        self.assertTrue(later['dev-b']['redeemable'])
        self.assertTrue(rechecked['all_redeemable'])
        self.assertEqual(self.commitment_rows('pv-joint-late'), frozen_commitments)
        self.assertTrue(self.store.audit()['verified'])

    def test_new_legal_conflict_after_confirmation_is_detected_without_rewrite(self):
        build_night_batch(self.store)
        self.ok(command('pv-conf', 'preview', flag=KIT, variant=TEMP, rank=8, start=1, end=16,
                        sdks=['dev-a', 'dev-b']))
        self.ok(command('cf-conf', 'approve_preview', preview='pv-conf', duty='duty-night',
                        mode='phased', windows=[{'sdk': 'dev-b', 'start': 8, 'end': 16}]))
        frozen_forecast = self.frozen_forecast_text('pv-conf')
        frozen_commitments = self.commitment_rows('pv-conf')

        # A second same-rank authorized lock directive legally joins the channel
        # after the confirmation and B syncs it.
        self.ok(command('grant-safety', 'grant', channel='field', owner='access-board',
                        issuer='safety', flag=KIT, rank=8, variants=['locked'], max_duration=16))
        self.ok(command('issue-new-lock', 'issue', grant='grant-safety', issuer='safety',
                         flag=KIT, variant='locked', at=2, start=8, end=16))
        self.ok(command('snapshot-b-conf', 'sync_emergency', sdk='dev-b', at=3))

        checked = self.ok(command('ck-conf', 'recheck_preview', preview='pv-conf', at=3))
        verdict = self.commitment_map(checked)['dev-b']
        self.assertFalse(verdict['redeemable'])
        self.assertEqual(verdict['reason'], 'override_conflict')
        self.assertEqual(verdict['blocked'],
                         [{'start': 8, 'end': 16, 'reason': 'override_conflict'}])
        winners = {winner for segment in verdict['segments'] for winner in segment['winners']}
        self.assertIn('issue-new-lock', winners)
        self.assertTrue(any(c['kind'] == 'directive_joined' and c['directive'] == 'issue-new-lock'
                            for c in verdict['changes']))
        # The signed promise itself still records the original good verdict.
        self.assertTrue(verdict['initial_fulfillable'])
        self.assertEqual(verdict['start'], 8)
        self.assertEqual(verdict['end'], 16)

        # Original evidence and window are untouched by the new observation.
        self.assertEqual(self.frozen_forecast_text('pv-conf'), frozen_forecast)
        self.assertEqual(self.commitment_rows('pv-conf'), frozen_commitments)
        self.assertTrue(self.store.audit()['verified'])

    def test_preview_rejects_unknown_batch_device_and_alias_ops_dispatch(self):
        build_night_batch(self.store)
        self.rejected(command('pv-ghost', 'preview', flag=KIT, variant=TEMP, rank=8,
                              start=1, end=16, sdks=['dev-a', 'ghost']), 'unknown_sdk')

        # The same workflow is reachable through the vocabulary aliases and
        # the per-terminal lock installer aliases.
        self.ok(command('lock-a-alias', 'add_local_lock', sdk='dev-a', flag=KIT,
                        variant='locked', level=8, opens=1, closes=16, by='night-watch'))
        locks = cache.local_locks(self.store.db, 'dev-a')
        self.assertEqual([row['id'] for row in locks], ['lock-a-alias'])
        self.ok(command('pv-alias', 'plan_preview', target_flag=KIT, target=TEMP,
                        authority_rank=8, window_start=1, window_end=16,
                        terminals=['dev-a', 'dev-b']))
        self.ok(command('cf-alias', 'approve_duty', preview='pv-alias', actor='duty-night',
                        plan='staged', window={'device': 'dev-b', 'from': 8, 'until': 16}))
        checked = self.ok(command('ck-alias', 'review', preview='pv-alias', now=3))
        self.assertTrue(any(c['sdk'] == 'dev-b' for c in checked['commitments']))
        self.assertTrue(self.store.audit()['verified'])

    def rows(self, name):
        return self.store.read_state()[name]


if __name__ == '__main__':
    unittest.main()
