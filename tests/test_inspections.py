import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from flagfederation import GROUPS, open_store

FIXTURES = Path(__file__).resolve().parent.parent / 'flagfederation' / 'fixtures'


class FieldInspectionTest(unittest.TestCase):
    def test_inspection_reconciles_observation_with_original_decision(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'inspections.sqlite'
            with closing(open_store(database)) as store:
                store.load(FIXTURES / 'inspection-setup.jsonl')
                results = store.load(FIXTURES / 'inspection-failure.jsonl', GROUPS['inspection'])
                self.assertEqual(results[1]['code'], 'wrong_inspection_owner')
                self.assertEqual(results[2]['outcome'], 'mismatch')
                def apply(key, op, **args):
                    return store.apply({'id': key, 'op': op, 'args': args})

                late = apply('late-round', 'plan_inspection', sdk='deck', flag='lab/after-hours', owner='lead',
                             opens=2, closes=4, expected='open')
                self.assertEqual(late['status'], 'inspection_planned')
                stale = apply('late-report', 'file_inspection', order='late-round', owner='lead',
                              evaluation='night-jo', observed='open')
                self.assertEqual(stale['code'], 'inspection_outside_window')
            with closing(open_store(database)) as store:
                self.assertTrue(store.audit()['verified'])
                reports = store.read_state()['inspection_reports']
                self.assertEqual([(r['evaluation'], r['outcome']) for r in reports], [('night-jo', 'mismatch')])
