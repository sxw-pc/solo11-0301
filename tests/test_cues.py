from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from flagfederation import open_store
from flagfederation.cue_rights import ROUTE_AUTHORITIES


class CueDeliveryTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'cues.sqlite3'
        self.store = open_store(self.path)
        self.addCleanup(lambda: self.store.close())

    def run_cue(self, key, operation, **args):
        return self.store.apply({'id': key, 'op': 'cue.' + operation, 'args': args})

    def prepare(self, key, route='overlap', order='kit-7'):
        grants = []
        for authority in sorted(ROUTE_AUTHORITIES[route]):
            grant = f'{order}-{route}-{authority}'
            self.run_cue(grant, 'grant', order=order, route=route, authority=authority)
            grants.append(grant)
        return self.run_cue(key, 'prepare', order=order, route=route, grants=grants,
                            deadline=8192, primary={'token': 'cabinet', 'start': 0, 'length': 4096},
                            translation={'token': 'armoire', 'start': 1024, 'length': 3072})

    def test_authorization_rendering_and_rule_rotation(self):
        self.run_cue('rules-1', 'revise', revision=1, quiet_ranges=[])
        counters = []
        self.store.db.set_trace_callback(lambda sql: counters.append(sql) if 'SELECT 1 FROM cue_quiet_ranges' in sql else None)
        overlap = self.prepare('overlap')
        self.store.db.set_trace_callback(None)
        self.assertEqual(len(counters), 3072)
        self.assertEqual((overlap['translation_start'], overlap['stop']), (1024, 4096))
        sequential = self.prepare('sequential', 'sequential')
        self.assertEqual((sequential['translation_start'], sequential['stop']), (4096, 7168))
        receipt = self.run_cue('already-heard', 'listen', pack='overlap', start=1023, stop=1026)
        self.assertEqual([frame['tokens'] for frame in receipt['frames']],
                         [['cabinet'], ['cabinet', 'armoire'], ['cabinet', 'armoire']])
        self.run_cue('rules-2', 'revise', revision=2, quiet_ranges=[{'start': 1025, 'stop': 1026}])
        self.store.close()
        self.store = open_store(self.path)
        self.assertEqual(self.prepare('next-overlap')['code'], 'cue_parallel_speech_blocked')
        self.assertEqual(self.prepare('next-sequential', 'sequential')['revision'], 2)
        restored = self.run_cue('read-heard', 'receipt', receipt='already-heard')
        self.assertEqual(restored['frames'], receipt['frames'])
        self.assertEqual(restored['revision'], 1)
        sequential_receipt = self.run_cue('seq-play', 'listen', pack='sequential', start=4095, stop=4097)
        self.assertEqual([frame['tokens'] for frame in sequential_receipt['frames']], [['cabinet'], ['armoire']])
