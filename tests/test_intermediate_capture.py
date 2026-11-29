import base64
import gzip
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from capture_wallet_intermediate import capture, capture_saved_activation

FIXTURE = Path(__file__).parent / 'fixtures' / 'historical-intermediate-sample.json.gz'


class IntermediateCaptureTests(unittest.TestCase):
    def test_reuses_a_validated_exact_raw_activation_without_refetching_its_transaction(self):
        fixture = json.loads(gzip.decompress(FIXTURE.read_bytes()))
        activation = fixture['activation']
        row = fixture['transactions'][0]['row']
        calls = []

        def alternate(endpoint, params):
            self.assertTrue(endpoint.startswith('blockchain/blocks/'))
            calls.append('block')
            return fixture['block']

        def legacy(endpoint, params):
            self.assertEqual(endpoint,'getConfigAll')
            calls.append('config')
            return {'ok':True, 'result':{'config':{'bytes':fixture['config']}}}

        evidence = capture_saved_activation(activation, fixture['wallet'], row,
                                            activation['chain_tip_digest'], activation['master_digest'], alternate, legacy)
        source_boc = bytes.fromhex(activation['raw']['alternate']['raw'])
        self.assertEqual(evidence['transactions'], [{**fixture['transactions'][0],
                                                      'boc':base64.b64encode(source_boc).decode('ascii')}])
        self.assertEqual(evidence['source_activation_digest'], activation['digest'])
        self.assertCountEqual(calls, ['block','config'])

    def test_pins_exact_shard_block_and_full_predecessor_sequence(self):
        fixture = json.loads(gzip.decompress(FIXTURE.read_bytes()))
        transactions = fixture['transactions']
        rows = [item['row'] for item in transactions]
        calls = []

        def center(endpoint, params):
            self.assertEqual(endpoint, 'transactions')
            self.assertEqual([base64.b64decode(h).hex() for h in params['hash']], [r['tx'] for r in rows])
            return {'transactions':[{'hash':r['tx'], 'account':fixture['wallet'], 'lt':r['lt'],
                                     'mc_block_seqno':r['mc_seqno'], 'block_ref':item['shard_block']}
                                    for r,item in zip(rows,transactions)]}

        def alternate(endpoint, params):
            self.assertTrue(endpoint.startswith('blockchain/blocks/'))
            self.assertIn(str(fixture['block']['seqno']), endpoint)
            calls.append(endpoint)
            return fixture['block']

        def legacy(endpoint, params):
            calls.append(endpoint)
            if endpoint == 'getConfigAll':
                self.assertEqual(params['seqno'], fixture['config_master_seqno'])
                return {'ok':True, 'result':{'config':{'bytes':fixture['config']}}}
            self.assertEqual(endpoint, 'getTransactions')
            self.assertEqual(params['limit'], 2)
            self.assertEqual(params['lt'], rows[-1]['lt'])
            return {'ok':True, 'result':[{'transaction_id':{'hash':r['tx'], 'lt':r['lt']}, 'data':item['boc']}
                                         for r,item in reversed(list(zip(rows,transactions)))]}

        observed = capture(fixture['wallet'], rows, rows[1]['tx'], center, alternate, legacy)
        self.assertEqual(observed['transactions'], transactions)
        self.assertEqual(observed['target_tx'], rows[1]['tx'])
        self.assertIsNone(observed['initial_account_boc'])
        self.assertEqual(len(calls), 3)
