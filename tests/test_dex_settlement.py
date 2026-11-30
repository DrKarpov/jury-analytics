import gzip
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from raw_trace import VerifiedTrace, TraceEvidenceError
from dex_settlement import inspect_settlements

FIXTURES = Path(__file__).parent / 'fixtures'


class DexSettlementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = json.loads(gzip.decompress((FIXTURES / 'tonapi-economic-traces.json.gz').read_bytes()))

    def trace(self, prefix):
        return next((trace, case) for trace, case in self.cases.items() if trace.startswith(prefix))

    def settle(self, prefix, center=None):
        trace, case = self.trace(prefix)
        legs = [(leg['movement'], leg['indexed']) for leg in case['evidence']]
        observed = {tx: row for leg in case['evidence'] for tx, row in leg['observed'].items()}
        return inspect_settlements(VerifiedTrace(case['raw'], trace), legs, observed, center or {})

    def test_ston_buy_reports_explicit_pton_principal_excluding_attached_ton(self):
        proof, = self.settle('5921c46f')['proofs']
        self.assertEqual((proof['protocol'], proof['side']), ('stonfi_v2', 'buy'))
        self.assertEqual((proof['native_amount_raw'], proof['jury_amount_raw']), ('10', '21'))
        self.assertEqual(proof['historical_code_status'], 'missing')

    def test_ston_sell_and_dedust_sell_are_distinct_legs_in_same_trace(self):
        proofs = {p['protocol']: p for p in self.settle('2bb02b42')['proofs']}
        self.assertEqual(set(proofs), {'stonfi_v2', 'dedust_v2'})
        self.assertEqual(proofs['stonfi_v2']['native_amount_raw'], '7044927563')
        self.assertEqual(proofs['dedust_v2']['jury_amount_raw'], '1314874802')
        self.assertNotEqual(proofs['stonfi_v2']['movement_id'], proofs['dedust_v2']['movement_id'])

    def test_dedust_buy_requires_pool_swap_event_independent_of_follow_up(self):
        proof, = (p for p in self.settle('e7caa556')['proofs'] if p['protocol']=='dedust_v2')
        self.assertEqual((proof['protocol'], proof['side']), ('dedust_v2', 'buy'))
        self.assertEqual(proof['jury_amount_raw'], '43362657821')
        self.assertGreater(int(proof['native_amount_raw']), 0)
        self.assertEqual(set(proof['fees_raw']), {'lp', 'creator', 'protocol', 'partner', 'referrer'})

    def test_serialized_body_disagrees_with_raw_body_copied_from_another_message(self):
        trace, case = self.trace('5921c46f')
        graph = VerifiedTrace(case['raw'], trace)
        pton = next(h for h in graph.txs if h.startswith('a2c5d586'))
        swap = next(h for h in graph.txs if h.startswith('86eb6da9'))
        original = graph.txs[pton]['in_msg']['raw_body']
        try:
            graph.txs[pton]['in_msg']['raw_body'] = graph.txs[swap]['in_msg']['raw_body']
            with self.assertRaises(TraceEvidenceError):
                graph.message_body(pton)
        finally:
            graph.txs[pton]['in_msg']['raw_body'] = original

    def test_historical_dedust_pool_code_checked_both_sides(self):
        from indexer import hash_id
        raw = json.loads(gzip.decompress((FIXTURES / 'toncenter-dex-transactions.json.gz').read_bytes()))
        rows = {hash_id(tx['hash']): tx for tx in raw['transactions']}
        proof, = (p for p in self.settle('e7caa556', rows)['proofs'] if p['protocol']=='dedust_v2')
        self.assertEqual(proof['historical_code_status'], 'matched')
        self.assertEqual(proof['native_amount_raw'], '13007756144')
        self.assertEqual(proof['fees_raw']['protocol'], '75773336')
        rows[proof['pool_tx']]['account_state_before']['code_hash'] = '0' * 64
        unknown, = (p for p in self.settle('e7caa556', rows)['proofs'] if p['protocol']=='dedust_v2')
        self.assertEqual(unknown['historical_code_status'], 'unknown_version')
        rows[proof['pool_tx']]['account_state_before']['hash'] = '0' * 64
        rejected = self.settle('e7caa556', rows)
        self.assertFalse(any(p['protocol']=='dedust_v2' for p in rejected['proofs']))
        self.assertIn('contradictory: historical transaction differs from the trace', rejected['unresolved'])

    def test_ston_requires_historical_router_evidence_for_full_match(self):
        from indexer import hash_id
        raw = json.loads(gzip.decompress((FIXTURES / 'toncenter-dex-transactions.json.gz').read_bytes()))
        rows = {hash_id(tx['hash']): tx for tx in raw['transactions']}
        proofs = self.settle('051fa6ea',rows)['proofs']
        proof, = (p for p in proofs if p['protocol']=='stonfi_v2')
        self.assertEqual(proof['historical_code'], {'ston_pool': 'matched', 'ston_pton': 'matched',
                                                  'ston_router': 'missing'})
        self.assertEqual(proof['native_amount_raw'], '518168970')
        moon, = (p for p in proofs if p['protocol']=='moon_clmm')
        self.assertEqual((moon['movement_id'],moon['native_amount_raw']),(proof['movement_id'],'574329321'))

    def test_moon_route_can_have_two_separate_legs_without_counting_gas_as_quote(self):
        fixture = json.loads(gzip.decompress((FIXTURES / 'moon-clmm-routes.json.gz').read_bytes()))
        trace, case = next((trace, case) for trace, case in fixture['traces'].items() if trace.startswith('303deb85'))
        legs = [(leg['movement'], leg['indexed']) for leg in case['evidence']]
        observed = {tx: row for leg in case['evidence'] for tx, row in leg['observed'].items()}
        proofs = inspect_settlements(VerifiedTrace(case['raw'],trace),legs,observed,fixture['history'])['proofs']
        self.assertEqual({(p['protocol'], p['side'], p['jury_amount_raw'], p['native_amount_raw']) for p in proofs}, {
            ('moon_clmm','buy','61997223356','18873723751'),
            ('moon_clmm','sell','61997223356','18728891055'),
        })

    def test_moon_payout_does_not_take_the_label_of_an_upstream_dedust_contract(self):
        fixture = json.loads(gzip.decompress((FIXTURES / 'moon-clmm-routes.json.gz').read_bytes()))
        trace, case = next((trace, case) for trace, case in fixture['traces'].items() if trace.startswith('758b3447'))
        legs = [(leg['movement'], leg['indexed']) for leg in case['evidence']]
        observed = {tx: row for leg in case['evidence'] for tx, row in leg['observed'].items()}
        proofs=inspect_settlements(VerifiedTrace(case['raw'],trace),legs,observed,fixture['history'])['proofs']
        proof, = (p for p in proofs if p['protocol']=='moon_clmm')
        self.assertEqual((proof['protocol'],proof['side'],proof['jury_amount_raw'],proof['native_amount_raw']),
                         ('moon_clmm','sell','48776954305','14810556139'))
        self.assertNotEqual(proof['owner'],proof['recipient'])
        upstream, = (p for p in proofs if p['protocol']=='dedust_v2')
        self.assertEqual(upstream['side'],'buy')
        self.assertEqual(upstream['movement_id'],proof['movement_id'])
        self.assertTrue(proof['shared_pool_delivery'])
        self.assertTrue(upstream['shared_pool_delivery'])

    def test_moon_payment_body_must_match_its_own_transaction_boc(self):
        fixture = json.loads(gzip.decompress((FIXTURES / 'moon-clmm-routes.json.gz').read_bytes()))
        trace, case = next((trace, case) for trace, case in fixture['traces'].items() if trace.startswith('303deb85'))
        legs = [(leg['movement'], leg['indexed']) for leg in case['evidence']]
        observed = {tx: row for leg in case['evidence'] for tx, row in leg['observed'].items()}
        graph=VerifiedTrace(case['raw'],trace)
        payout, = (t['in_msg'] for t in graph.txs.values() if t['in_msg']['op_code']=='0x9d142643')
        payout['raw_body']=next(t['in_msg']['raw_body'] for t in graph.txs.values() if t['in_msg']['op_code']=='0xd151210f')
        proofs=inspect_settlements(graph,legs,observed,fixture['history'])['proofs']
        self.assertEqual([p['side'] for p in proofs if p['protocol']=='moon_clmm'],['buy'])
