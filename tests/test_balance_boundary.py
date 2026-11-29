import gzip
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from balance_boundary import block_boundary, capture_states, journal_at_block
from boundary_account_state import inspect_account
from capture_boundary_finality import capture
from indexer import TOKEN
from reconcile_boundary import reconcile

FIXTURE = Path(__file__).parent / 'fixtures' / 'common-boundary-sample.json.gz'


def sample():
    return json.loads(gzip.decompress(FIXTURE.read_bytes()))


class BalanceBoundaryTests(unittest.TestCase):
    def test_boundary_reconciliation_requires_complete_membership_and_conserves_supply(self):
        block = {'seqno':108169309}
        shared = {'boundary':block, 'block_digest':'block'}
        cohort = {**shared, 'plan_digest':'plan', 'observation_heads_digest':'heads'}
        balances = {**cohort, 'digest':'balance', 'in_scope_wallets':2, 'observed_wallets':2,
                    'compared_wallets':2, 'wallet_verdicts':{'equal':2}, 'observed_wallet_sum_raw':'80',
                    'journal_wallet_sum_raw':'80', 'inflight_raw':'20', 'inflight_messages':1,
                    'master':{'status':'equal', 'observed_raw':'100'}, 'observed_zero_balances':1,
                    'historical_journal_digest':'journal', 'unresolved_journal_observations':{}}
        merkle = {**cohort, 'digest':'merkle', 'verified_wallets':2, 'master_proof_verified':True, 'failures':{}}
        finality = {**shared, 'digest':'finality', 'forward_links':1}
        complete = reconcile(balances, merkle, finality)
        self.assertEqual(complete['cohort_status'], 'reconciled')
        self.assertEqual(reconcile({**balances, 'digest':'later-balance-run', 'elapsed_seconds':1.23},
                                   merkle, finality), complete)
        partial = {**balances, 'in_scope_wallets':3}
        self.assertEqual(reconcile(partial, merkle, finality)['cohort_status'], 'pending')
        bad_supply = {**balances, 'master':{'status':'equal', 'observed_raw':'99'}}
        self.assertEqual(reconcile(bad_supply, merkle, finality)['cohort_status'], 'discrepancy')
        with self.assertRaisesRegex(ValueError, 'observation_heads_digest'):
            reconcile(balances, {**merkle, 'observation_heads_digest':'different'}, finality)

    def test_finality_capture_pins_proof_and_signature_queries_to_exact_blocks(self):
        import tempfile
        from genesis_checkpoint import signed

        data = sample()
        fixture_path = FIXTURE.with_name('masterchain-finality-sample.json.gz')
        fixture = json.loads(gzip.decompress(fixture_path.read_bytes()))
        requested = []

        def center(endpoint, params):
            self.assertEqual(endpoint, 'blocks')
            self.assertEqual(params['seqno'], fixture['key']['seqno'])
            return fixture['key_center']

        def alternate(endpoint, params):
            if endpoint.startswith('blockchain/blocks/'):
                self.assertIn(str(fixture['key']['seqno']), endpoint)
                return fixture['key_alternate']
            self.assertEqual(endpoint, 'liteserver/get_block_proof')
            self.assertIn(fixture['key']['root_hash'], params['known_block'])
            self.assertIn(fixture['target']['file_hash'], params['target_block'])
            return fixture['raw']

        def signatures(seqno, *, deadline):
            requested.append(seqno)
            return fixture['forward_signatures'][str(seqno)]

        with tempfile.TemporaryDirectory() as folder:
            archive = Path(folder) / str(fixture['target']['seqno'])
            archive.mkdir()
            block = signed({'version':1, 'boundary':fixture['target'], 'center':data['center_block'],
                            'alternate':{**data['block'], 'prev_key_block_seqno':fixture['key']['seqno']}})
            (archive/'block.json').write_text(json.dumps(block))
            evidence = capture(archive, center, alternate, signatures)
            self.assertEqual(requested, [108250286])
            self.assertEqual(evidence['block_digest'], block['digest'])
            self.assertEqual(evidence['key'], fixture['key'])
            self.assertFalse((archive/'finality.json').exists())

    def test_real_common_boundary_verifies_positive_zero_and_supply(self):
        data = sample()
        block = block_boundary(data['center_block'], data['block'])
        self.assertEqual(block['seqno'], 108169309)
        self.assertEqual(block['time'], 1795796632)
        for entry in data['samples']:
            with self.subTest(wallet=entry['wallet']):
                result = inspect_account(entry['raw'], block, entry['wallet'], entry['row'])
                self.assertEqual(result['balance_raw'], str(entry['expected']))
                self.assertEqual(result['state_hash'], entry['row']['state_after'])
        master = data['master']
        result = inspect_account(master['raw'], block, TOKEN, master['row'])
        self.assertEqual(result['supply_raw'], '2000000000000000')

    def test_rejects_cross_block_or_wrong_after_state(self):
        data = sample()
        entry = data['samples'][0]
        block = block_boundary(data['center_block'], data['block'])
        raw = entry['raw']
        with self.assertRaisesRegex(ValueError, 'different master block'):
            inspect_account({**raw, 'id':{**raw['id'],'seqno':block['seqno']-1}},
                            block, entry['wallet'], entry['row'])
        with self.assertRaisesRegex(ValueError, 'account state hash differs'):
            inspect_account(raw, block, entry['wallet'], {**entry['row'],'state_after':'00'*32})
        with self.assertRaisesRegex(ValueError, 'provider master block mismatch'):
            block_boundary(data['center_block'], {**data['block'],'file_hash':'00'*32})

    def test_retains_inflight_tokens_when_receipt_is_after_block(self):
        wallet_a, wallet_b = '0:'+'11'*32, '0:'+'22'*32
        wallets = {wallet_a:{'tx':'a'},wallet_b:{'tx':'b'}}
        def posting(kind, tx, left, right):
            return {'kind':kind,'tx':tx,'postings':[
                {'account':left,'delta_raw':'-10'}, {'account':right,'delta_raw':'10'}]}
        journal = [
            posting('master_distribution_send','master','external:master_distributions','transit:mint'),
            posting('master_distribution_receive','a','transit:mint',wallet_a),
            posting('paired_internal_send','a',wallet_a,'transit:payment'),
            posting('paired_internal_receive','b','transit:payment',wallet_b),
        ]
        result = journal_at_block(journal, wallets, {'a':10,'b':11}, 10)
        self.assertEqual(result['wallet_balances'], {wallet_a:'0',wallet_b:'0'})
        self.assertEqual(result['inflight_raw'], '10')
        self.assertEqual(result['master_distributions_raw'], '10')

    def test_resume_uses_saved_state_and_preserves_digest(self):
        import tempfile
        import time
        from genesis_checkpoint import signed

        data = sample()
        boundary = block_boundary(data['center_block'], data['block'])
        chosen = data['samples'][0]
        wallet = chosen['wallet']
        plan = signed({'boundary':boundary, 'master_tip':data['master']['row'],
                       'master_distributions_raw':'2000000000000000',
                       'wallet_tips':{wallet:chosen['row']},
                       'wallet_balances':{wallet:str(chosen['expected'])}})
        raw = {TOKEN:data['master']['raw'],wallet:chosen['raw']}
        calls = []
        def fetch(endpoint, params):
            account = endpoint.rsplit('/', 1)[1]
            self.assertIn(str(boundary['seqno']), params['target_block'])
            calls.append(account)
            return raw[account]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            first, versions, *_ = capture_states(path, plan, fetch, 1, time.monotonic()+4)
            self.assertEqual(set(first), {TOKEN})
            second, resumed, *_ = capture_states(path, plan, fetch, 1, time.monotonic()+4)
            self.assertEqual(calls, [TOKEN,wallet])
            self.assertEqual(second[wallet]['status'], 'equal')
            self.assertEqual(resumed[TOKEN]['digest'], versions[TOKEN]['digest'])
            cold, readback, used, *_ = capture_states(path, plan, fetch, 0, time.monotonic()+4)
            self.assertEqual(used, 0)
            self.assertEqual(cold, second)
            self.assertEqual(readback, resumed)
