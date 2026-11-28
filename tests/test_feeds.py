import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from flagfederation import GROUPS, open_store

FIXTURES = Path(__file__).resolve().parent.parent / 'flagfederation' / 'fixtures'


class FeedTest(unittest.TestCase):
    def test_capacity_and_shutdown_remain_distinct(self):
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / 'ops.sqlite'
            with closing(open_store(database)) as store:
                store.load(FIXTURES / 'power-setup.jsonl')
                values = store.load(FIXTURES / 'power-failure.jsonl', GROUPS['power'])
                self.assertEqual(values[2]['code'], 'feed_capacity_exceeded')
                self.assertEqual(values[3]['status'], 'feed_closed')
                retry = store.apply({'id': 'try-closed', 'op': 'bind_load',
                                     'args': {'sdk': 'backup', 'feed': 'a', 'units': 1}})
                self.assertEqual(retry['code'], 'feed_closed')
            with closing(open_store(database)) as store:
                self.assertTrue(store.audit()['verified'])
                self.assertEqual(store.read_state()['power_loads'][0]['state'], 'active')
