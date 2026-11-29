import base64
import sys
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from capture_shard_history import advance
from genesis_checkpoint import ANCHOR, checked, signed
from indexer import publish
from recovery import read


class ShardHistoryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.args = Namespace(store=root, queue=root/'queue.json', archive=root/'archive', intervals=1, seconds=30)
        self.args.archive.mkdir()
        self.wallet = '0:' + 'a'*64
        self.ids = ['1'*64, '2'*64, '3'*64]
        self.rows = {tx: (self.wallet, {'tx': tx, 'lt': n, 'mc_seqno': 100+n//2,
                     'after': 'active', 'code_after': None}) for n, tx in enumerate(self.ids)}
        self.queue = {'version': 1, 'historical_cutoff': ANCHOR, 'master_digest': 'master',
                      'intervals': [{'master_seqno': 100, 'wallets': {self.wallet: self.ids[:2]}},
                                    {'master_seqno': 101, 'wallets': {self.wallet: self.ids[2:]}}]}
        publish(signed(self.queue), self.args.queue)
        self.requests = []
        self.replays = []
        self.bad_route = False

    def center(self, endpoint, params, *, deadline):
        self.assertEqual(endpoint, 'transactions')
        wanted = [base64.b64decode(tx).hex() for tx in params['hash']]
        self.requests.append(wanted)
        ref = {'workchain': 0, 'shard': '8000000000000000', 'seqno': 302}
        return {'transactions': [{'hash': tx, 'account': self.wallet, 'lt': self.rows[tx][1]['lt'],
                 'mc_block_seqno': self.rows[tx][1]['mc_seqno']+int(self.bad_route and tx == self.ids[1]),
                 'block_ref': ref} for tx in wanted]}

    def prepare(self, folder, key, *_):
        self.assertEqual(key, (0, '8000000000000000', 302))
        return folder/'context', folder/'proof', folder/'boc', folder/'batch', 'context'

    def replay(self, args, *, catalog, deadline):
        seq = catalog['master_seqno']
        ids = [row['tx'] for row in catalog['wallets'][self.wallet]]
        if seq == 100 and seq not in self.replays:
            ids = ids[:1]
        self.replays.append(seq)
        return {'recovered': ids, 'digest': 'proof-result'}

    def run_queue(self):
        return advance(self.args, center=self.center, prepare=self.prepare, replay=self.replay,
                       load_history=lambda _: ('master', None, None, Namespace(rows=self.rows), None))

    def test_routes_and_verified_intervals_resume_without_duplicate_requests(self):
        first = self.run_queue()
        self.assertEqual((first['verified'], first['completed_intervals']), (1, 0))
        second = self.run_queue()
        self.assertEqual((second['verified'], second['completed_intervals']), (2, 1))
        third = self.run_queue()
        self.assertEqual((third['newly_verified'], third['remaining']), (1, 0))
        fourth = self.run_queue()
        self.assertEqual((fourth['visited_this_run'], fourth['newly_verified']), (0, 0))
        self.assertEqual(self.requests, [self.ids[:2], self.ids[2:]])
        self.assertEqual(self.replays, [100, 101, 100])

    def test_budget_interruption_resumes_the_current_interval(self):
        clock = [0]
        replay = self.replay

        def slow_replay(*args, **kwargs):
            result = replay(*args, **kwargs)
            clock[0] = self.args.seconds
            return result

        self.replay = slow_replay
        with patch('capture_shard_history.time.monotonic', side_effect=lambda: clock[0]):
            first = self.run_queue()
        self.assertEqual(first['verified'], 1)
        self.assertEqual(read(self.args.archive/'cursor.json')['next'], 0)

        self.replay = replay
        second = self.run_queue()
        self.assertEqual(second['completed_intervals'], 1)
        self.assertEqual(self.requests, [self.ids[:2]])
        self.assertEqual(self.replays, [100, 100])

    def test_batch_with_forged_route_is_retried_without_persisting_it(self):
        self.bad_route = True
        self.args.intervals = 2
        first = self.run_queue()
        self.assertEqual(first['missing_routes'], 3)
        self.assertEqual(first['errors'][0]['phase'], 'routes')
        self.assertFalse((self.args.archive/'100'/'progress.json').exists())
        self.bad_route = False
        second = self.run_queue()
        self.assertEqual(second['verified'], 2)
        self.assertEqual(second['missing_routes'], 0)

    def test_source_revision_and_checkpoint_integrity_are_checked(self):
        self.run_queue()
        row = self.rows[self.ids[0]][1]
        row['lt'] += 1
        with self.assertRaisesRegex(ValueError, 'different queue or source revision'):
            self.run_queue()
        row['lt'] -= 1
        path = self.args.archive/'100'/'progress.json'
        record = checked(read(path))
        record['blocks']['0-8000000000000000-302']['verified'] = [self.ids[2]]
        publish(signed({k: v for k, v in record.items() if k != 'digest'}), path)
        with self.assertRaisesRegex(ValueError, 'foreign transaction'):
            self.run_queue()
