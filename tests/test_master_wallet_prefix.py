import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from genesis_checkpoint import ANCHOR
from master_wallet_prefix import acquire

WALLET = '0:' + 'aa' * 32
MASTER = 'ff' * 32
PROOF = {'digest': '11' * 32, 'edge': {'peer': WALLET},
         'counterpart': {'tx': '22' * 32, 'lt': 42, 'time': ANCHOR + 2}, 'target': ANCHOR + 2}


class MasterWalletPrefixTests(unittest.TestCase):
    def test_root_receipt_does_not_inject_an_isolated_row(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            with patch('master_wallet_prefix.capture', side_effect=ValueError('predecessor missing')):
                bases, stats = acquire(folder, [PROOF], set(), MASTER, limit=1)
            self.assertEqual(bases, {})
            self.assertEqual(stats['attempted'], 1)
            self.assertEqual(stats['pending_failures'], 1)

    def test_known_wallet_is_not_acquired_again(self):
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            with patch('master_wallet_prefix.capture') as capture:
                bases, stats = acquire(folder, [PROOF], {WALLET}, MASTER, limit=1)
            capture.assert_not_called()
            self.assertEqual(bases, {})
            self.assertEqual(stats['attempted'], 0)

    def test_real_mint_receipt_prefix_reuses_identity_verifier_and_cold_replays(self):
        import gzip
        import json
        fixture = Path(__file__).parent / 'fixtures' / 'frontier-prefix-evidence.json.gz'
        saved = json.loads(gzip.decompress(fixture.read_bytes()))['master_receipt']
        row, wallet = saved['row'], saved['wallet']
        proof = {'digest':saved['digest'], 'edge':{'peer':wallet}, 'counterpart':row, 'target':row['time']}
        def center(endpoint, params):
            self.assertEqual(params['end_lt'], row['lt'])
            return saved['raw']['center']
        def alternate(endpoint, params):
            self.assertEqual(params['before_lt'], row['lt'] + 1)
            return {'transactions':[saved['raw']['alternate']]}
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            bases, stats = acquire(folder, [proof], set(), saved['master_digest'], center, alternate, limit=1)
            self.assertEqual(bases[wallet]['rows'], [row])
            self.assertEqual(stats['new_pages'], 1)
            restored, next_stats = acquire(folder, [proof], set(), saved['master_digest'],
                                          lambda *_: self.fail('unexpected request'),
                                          lambda *_: self.fail('unexpected request'), limit=1)
            self.assertEqual(restored, bases)
            self.assertEqual(next_stats['attempted'], 0)
