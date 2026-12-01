import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from flagfederation import open_store
from flagfederation.cue_rights import ROUTE_AUTHORITIES
from flagfederation.journal import encoded


class CueDeliveryTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'cues.sqlite3'
        self.store = open_store(self.path)
        self.addCleanup(lambda: self.store.close())

    def run_cue(self, key, operation, **args):
        return self.store.apply({'id': key, 'op': 'cue.' + operation, 'args': args})

    def grant(self, route, order='kit-7'):
        grants = []
        for authority in sorted(ROUTE_AUTHORITIES[route]):
            grant = f'{order}-{route}-{authority}'
            self.run_cue(grant, 'grant', order=order, route=route, authority=authority)
            grants.append(grant)
        return grants

    def prepare(self, key, route='overlap', order='kit-7', grants=None, deadline=8192):
        return self.run_cue(key, 'prepare', order=order, route=route,
                            grants=self.grant(route, order) if grants is None else grants,
                            deadline=deadline, primary={'token': 'cabinet', 'start': 0, 'length': 4096},
                            translation={'token': 'armoire', 'start': 1024, 'length': 3072})

    def reopen(self):
        self.store.close()
        self.store = open_store(self.path)

    def stored(self, table, key, column='frames', id_column=None):
        id_column = id_column or ('pack' if table == 'cue_packs' else 'id')
        row = self.store.db.execute(f'SELECT {column} FROM {table} WHERE {id_column}=?', (key,)).fetchone()
        return row[0]

    def command_result(self, key):
        return self.store.db.execute('SELECT result FROM command_log WHERE id=?', (key,)).fetchone()[0]

    def quiet_queries(self, operation):
        counter = []
        self.store.db.set_trace_callback(
            lambda sql: counter.append(sql) if 'cue_quiet_ranges' in sql else None)
        try:
            result = operation()
        finally:
            self.store.db.set_trace_callback(None)
        return result, len(counter)

    def test_compact_overlap_pack_segmented_listening_and_duplicate_tokens(self):
        self.run_cue('rules-1', 'revise', revision=1, quiet_ranges=[])
        overlap, calls = self.quiet_queries(lambda: self.prepare('overlap'))
        self.assertLessEqual(calls, 8)
        self.assertEqual((overlap['translation_start'], overlap['stop']), (1024, 4096))

        # The pack, the receipt and the command log stay compact: no per-tick copy.
        pack_raw = self.stored('cue_packs', 'overlap')
        self.assertEqual(json.loads(pack_raw)['version'], 2)
        self.assertNotIn('"tick"', pack_raw)

        receipt = self.run_cue('already-heard', 'listen', pack='overlap', start=1023, stop=1026)
        self.assertEqual([frame['tokens'] for frame in receipt['frames']],
                         [['cabinet'], ['cabinet', 'armoire'], ['cabinet', 'armoire']])
        self.assertEqual(receipt['progress'], {'primary_played': 3, 'translation_played': 2})
        self.assertEqual(receipt['segments'][0]['roles'], ['primary'])
        receipt_raw = self.stored('cue_receipts', 'already-heard')
        self.assertNotIn('"tick"', receipt_raw)
        logged = self.command_result('already-heard')
        self.assertNotIn('"tick"', logged)
        self.assertEqual(json.loads(logged)['frame_count'], 3)
        # Repeating the same confirmed command still returns the expanded view.
        self.assertEqual(self.run_cue('already-heard', 'listen', pack='overlap', start=1023, stop=1026),
                         receipt)

        # Same token names on both routes still count every translation tick.
        small = self.run_cue('small', 'prepare', order='small-order', route='overlap',
                             grants=self.grant('overlap', 'small-order'), deadline=8,
                             primary={'token': 'cabinet', 'start': 0, 'length': 3},
                             translation={'token': 'cabinet', 'start': 2, 'length': 3})
        self.assertEqual((small['start'], small['stop']), (0, 5))
        heard = self.run_cue('small-heard', 'listen', pack='small', start=2, stop=5)
        self.assertEqual([frame['tokens'] for frame in heard['frames']],
                         [['cabinet', 'cabinet'], ['cabinet'], ['cabinet']])
        self.assertEqual(heard['progress']['translation_played'], 3)
        restored = self.run_cue('small-read', 'receipt', receipt='small-heard')
        self.assertEqual(restored['progress']['translation_played'], 3)

    def test_adjacent_quiet_windows_are_half_open(self):
        self.run_cue('rules-1', 'revise', revision=1, quiet_ranges=[])
        self.prepare('overlap')
        self.run_cue('rules-2', 'revise', revision=2,
                     quiet_ranges=[{'start': 2048, 'stop': 2049}, {'start': 2049, 'stop': 2050}])
        blocked = self.prepare('next-overlap')
        self.assertEqual((blocked['status'], blocked['code']), ('rejected', 'cue_parallel_speech_blocked'))
        self.assertEqual(blocked['detail'], 'tick=2048')
        sequential = self.prepare('next-sequential', 'sequential')
        self.assertEqual((sequential['translation_start'], sequential['stop']), (4096, 7168))

    def test_routes_mix_and_rule_rotation(self):
        self.run_cue('rules-1', 'revise', revision=1, quiet_ranges=[])
        overlap = self.prepare('overlap')
        sequential = self.prepare('sequential', 'sequential')
        self.assertEqual((overlap['start'], overlap['translation_start'], overlap['stop']), (0, 1024, 4096))
        self.assertEqual((sequential['translation_start'], sequential['stop']), (4096, 7168))

        both = self.run_cue('overlap-heard', 'listen', pack='overlap', start=1024, stop=1025)
        self.assertEqual(both['frames'][0]['tokens'], ['cabinet', 'armoire'])
        ended = self.run_cue('overlap-ended', 'listen', pack='overlap', start=4096, stop=4097)
        self.assertEqual((ended['status'], ended['code']), ('rejected', 'invalid_integer'))

        lead = self.run_cue('sequential-lead', 'listen', pack='sequential', start=1024, stop=1025)
        start_translation = self.run_cue('sequential-translation', 'listen', pack='sequential',
                                         start=4096, stop=4097)
        last = self.run_cue('sequential-last', 'listen', pack='sequential', start=7167, stop=7168)
        self.assertEqual(lead['frames'][0]['tokens'], ['cabinet'])
        self.assertEqual(start_translation['frames'][0]['tokens'], ['armoire'])
        self.assertEqual(last['frames'][0]['tokens'], ['armoire'])

        mixed = self.run_cue('mixed', 'prepare', order='kit-7', route='overlap',
                             grants=['kit-7-overlap-facilitator', 'kit-7-sequential-interpreter'],
                             deadline=8192, primary={'token': 'cabinet', 'start': 0, 'length': 4096},
                             translation={'token': 'armoire', 'start': 1024, 'length': 3072})
        self.assertEqual((mixed['status'], mixed['code']), ('rejected', 'cue_grant_wrong_order_or_route'))

        self.run_cue('rules-2', 'revise', revision=2, quiet_ranges=[{'start': 2048, 'stop': 2049}])
        blocked = self.prepare('next-overlap')
        self.assertEqual(blocked['detail'], 'tick=2048')
        rotated = self.prepare('next-sequential', 'sequential')
        self.assertEqual((rotated['revision'], rotated['stop']), (2, 7168))

    def test_partial_play_then_continuation_survives_rule_change_and_reopen(self):
        self.run_cue('rules-1', 'revise', revision=1, quiet_ranges=[])
        self.prepare('overlap')
        old = self.run_cue('first-half', 'listen', pack='overlap', start=0, stop=2048)
        self.assertEqual(old['progress'], {'primary_played': 2048, 'translation_played': 1024})
        old_frames = old['frames']

        self.run_cue('rules-2', 'revise', revision=2, quiet_ranges=[{'start': 2048, 'stop': 2049}])
        self.reopen()

        restored = self.run_cue('read-first-half', 'receipt', receipt='first-half')
        self.assertEqual(restored['revision'], 1)
        self.assertEqual(restored['frames'], old_frames)
        self.assertEqual(restored['progress'], {'primary_played': 2048, 'translation_played': 1024})

        still_overlap = self.run_cue('overlap-resume', 'resume', pack='overlap', route='overlap',
                                     grants=self.grant('overlap'))
        self.assertEqual((still_overlap['status'], still_overlap['code']),
                         ('rejected', 'cue_parallel_speech_blocked'))
        self.assertEqual(still_overlap['detail'], 'tick=2048')

        continued = self.run_cue('sequential-resume', 'resume', pack='overlap', route='sequential',
                                 grants=self.grant('sequential'))
        self.assertEqual((continued['start'], continued['stop']), (2048, 6144))
        self.assertEqual(continued['frames'][0], {'tick': 2048, 'tokens': ['cabinet']})
        self.assertEqual(continued['frames'][2047], {'tick': 4095, 'tokens': ['cabinet']})
        self.assertEqual(continued['frames'][2048], {'tick': 4096, 'tokens': ['armoire']})
        self.assertEqual(continued['frames'][-1], {'tick': 6143, 'tokens': ['armoire']})
        self.assertEqual(continued['progress'], {'primary_played': 2048, 'translation_played': 2048})
        self.assertEqual(continued['revision'], 2)

        # The historical segment and its translation count never move.
        self.assertEqual(self.run_cue('read-first-half-again', 'receipt', receipt='first-half')['frames'],
                         old_frames)
        self.assertEqual(self.run_cue('read-first-half-progress', 'receipt', receipt='first-half')['progress'],
                         {'primary_played': 2048, 'translation_played': 1024})
        aggregated = self.run_cue('progress', 'progress', pack='overlap')
        self.assertEqual(aggregated['progress'], {'primary_played': 4096, 'translation_played': 3072})

        # Repeating the confirmed command (same id, or a new id with the same
        # material) cannot advance progress twice.
        self.assertEqual(self.run_cue('sequential-resume', 'resume', pack='overlap', route='sequential',
                                      grants=self.grant('sequential')), continued)
        self.run_cue('sequential-resume-2', 'resume', pack='overlap', route='sequential',
                     grants=self.grant('sequential'))
        self.assertEqual(self.run_cue('progress-again', 'progress', pack='overlap')['progress'],
                         {'primary_played': 4096, 'translation_played': 3072})
        self.assertEqual(self.run_cue('read-first-half-last', 'receipt', receipt='first-half')['frames'],
                         old_frames)

    def test_partial_play_can_continue_through_plain_listen_after_grants(self):
        self.run_cue('rules-1', 'revise', revision=1, quiet_ranges=[])
        self.prepare('overlap')
        self.run_cue('first-half', 'listen', pack='overlap', start=0, stop=2048)
        self.run_cue('rules-2', 'revise', revision=2, quiet_ranges=[{'start': 2048, 'stop': 2049}])
        self.reopen()

        blocked = self.run_cue('overlap-only', 'listen', pack='overlap', start=2048, stop=4096)
        self.assertEqual((blocked['status'], blocked['code']), ('rejected', 'cue_parallel_speech_blocked'))
        self.grant('sequential')
        continued = self.run_cue('plain-continue', 'listen', pack='overlap', start=2048, stop=6144)
        self.assertEqual((continued['start'], continued['stop'], continued['route']), (2048, 6144, 'sequential'))
        self.assertEqual(continued['frames'][0]['tokens'], ['cabinet'])
        self.assertEqual(continued['frames'][-1]['tokens'], ['armoire'])

    def test_existing_legacy_pack_and_receipt_remain_readable(self):
        self.run_cue('rules-1', 'revise', revision=1, quiet_ranges=[])
        frames = [{'tick': tick, 'tokens': ['cabinet'] if tick < 1024 else ['cabinet', 'armoire']}
                  for tick in range(4096)]
        self.store.db.execute('INSERT INTO cue_packs VALUES (?,?,?,?,?)',
                              ('legacy', 'kit-7', 'overlap', 1, encoded(frames)))
        self.store.db.execute('INSERT INTO cue_receipts VALUES (?,?,?,?,?,?)',
                              ('legacy-heard', 'legacy', 0, 2048, 1, encoded(frames[:2048])))
        self.reopen()

        restored = self.run_cue('legacy-read', 'receipt', receipt='legacy-heard')
        self.assertEqual((restored['revision'], len(restored['frames'])), (1, 2048))
        self.assertEqual(restored['frames'][1024]['tokens'], ['cabinet', 'armoire'])
        heard = self.run_cue('legacy-listen', 'listen', pack='legacy', start=1023, stop=1026)
        self.assertEqual([frame['tokens'] for frame in heard['frames']],
                         [['cabinet'], ['cabinet', 'armoire'], ['cabinet', 'armoire']])
        # Legacy rows keep their old shape and stay openable, while a new
        # receipt taken from them is written compactly.
        self.assertIn('"tick"', self.stored('cue_packs', 'legacy'))
        self.assertNotIn('"tick"', self.stored('cue_receipts', 'legacy-listen'))
        self.assertEqual(self.run_cue('legacy-listen-read', 'receipt', receipt='legacy-listen')['frames'],
                         heard['frames'])
