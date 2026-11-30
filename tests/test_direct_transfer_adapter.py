import gzip
import json
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from direct_transfer_adapter import evaluate
from economic_raw import run
from discrepancy import tree_index

FIXTURE = Path(__file__).parent / 'fixtures' / 'tonapi-economic-traces.json.gz'

def cases():
    return json.loads(gzip.decompress(FIXTURE.read_bytes()))

def outcome(trace, case):
    e = case['evidence'][0]
    return evaluate(case['raw'], trace, e['indexed'], e['movement'], e['observed'])

class RawTraceEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.direct = '1fd70c7f916a0338d1a0d686c3a1531a1ff4caface12d4c3e33c939cabad16f9'
        self.compound = 'd2fe4dc63da140fc6ba6af607c7cdb22a1e634d0f935aaed7b08d5b286bee4e9'
        self.data = cases()

    def test_empty_trace_outputs_and_inert_notification(self):
        result = outcome(self.direct, self.data[self.direct])
        self.assertEqual(result['status'], 'supported', result)
        proof = result['proof']
        self.assertEqual(proof['movement_id'], 'ae9d18960fc99756505e08a6e2c5255a81a3b749c4ee61bffadbd7ea72d47f6d')
        self.assertEqual(proof['amount_raw'], '10000000000')
        self.assertEqual(proof['no_gas_notification_count'], 1)

    def test_missing_child_is_retryable_even_when_out_msgs_are_empty(self):
        case = self.data[self.direct]
        case['raw']['children'][0]['children'] = []
        self.assertEqual(outcome(self.direct, case).get('category'), 'incomplete')

    def test_incorrect_boc_or_independent_rows_cannot_support_transfer(self):
        case = self.data[self.direct]
        sender = case['evidence'][0]['indexed']['tx']
        txs = tree_index(case['raw'], self.direct)
        txs[sender]['raw'] = txs[self.direct]['raw']
        self.assertEqual(outcome(self.direct, case).get('category'), 'contradictory')
        case = cases()[self.direct]
        case['evidence'][0]['observed'][sender][1]['out'][0]['amount_raw'] = '1'
        self.assertEqual(outcome(self.direct, case).get('category'), 'contradictory')

    def test_unparseable_response_is_distinct_from_incomplete_graph(self):
        case = self.data[self.direct]
        case['raw']['children'][0]['transaction']['raw'] = '00'
        self.assertEqual(outcome(self.direct, case).get('category'), 'provider_format')

    def test_unsupported_trace_is_retained_and_replayed_without_refetch(self):
        case = self.data[self.compound]
        e = case['evidence'][0]
        self.assertEqual(outcome(self.compound, case).get('category'), 'unsupported')
        record = {**e['movement'], 'trace': self.compound, 'index_tx': e['indexed']['tx'],
                  'status': 'delivery_bound_no_economic_claim', 'claim': None}
        history = SimpleNamespace(traces={self.compound: [e['indexed']]}, events=defaultdict(list), head='1' * 64, cutoff=1795884623)
        with tempfile.TemporaryDirectory() as d:
            first = run(Path(d), [record], history, e['observed'], fetch=lambda *_: case['raw'])
            second = run(Path(d), [record], history, e['observed'], fetch=lambda *_: self.fail('unexpected fetch'))
            self.assertEqual(first['new_observations'], 1)
            self.assertEqual(second['new_observations'], 0)
            self.assertEqual(second['raw_observation_counts'], {'unsupported': 1})
            self.assertEqual(second['raw_supported_direct_transfer_shapes'], 0)

    def test_partial_then_complete_retains_both_responses(self):
        case = self.data[self.direct]
        incomplete = cases()[self.direct]['raw']
        incomplete['children'] = []
        e = case['evidence'][0]
        record = {**e['movement'], 'trace': self.direct, 'index_tx': e['indexed']['tx'],
                  'status': 'bound_transfer_claim', 'claim': {'kind': 'transfer'}}
        history = SimpleNamespace(traces={self.direct: [e['indexed']]}, events=defaultdict(list), head='1' * 64, cutoff=1795884623)
        with tempfile.TemporaryDirectory() as d:
            store = Path(d)
            with patch('economic_raw.time.time', return_value=1795885000):
                first = run(store, [record], history, e['observed'], fetch=lambda *_: incomplete)
                self.assertEqual(first['raw_observation_counts'], {'incomplete': 1})
                self.assertEqual(first['pending_failures'], 1)
            with patch('economic_raw.time.time', return_value=1795885601):
                second = run(store, [record], history, e['observed'], fetch=lambda *_: case['raw'])
                self.assertEqual(second['raw_supported_direct_transfer_shapes'], 1)
                self.assertEqual(second['pending_failures'], 0)
                self.assertEqual(second['archived_observations'], 2)

    def test_shared_route_evidence_keeps_all_compared_delivery_legs(self):
        from economic_raw import inspect_routes
        for prefix, expected in (('5921c46f', 1), ('2bb02b42', 2), ('e7caa556', 2)):
            trace = next(t for t in self.data if t.startswith(prefix))
            case = self.data[trace]
            legs = [(e['movement'], e['indexed']) for e in case['evidence']]
            observed = {tx: row for e in case['evidence'] for tx, row in e['observed'].items()}
            result = inspect_routes(case['raw'], trace, legs, observed)
            self.assertEqual(len(result['paired_deliveries']), expected, result)
            self.assertEqual(result['economic_kind'], 'unknown')
            self.assertEqual(result['status'], 'route_inputs_available', result['graph_issue_counts'])
            self.assertEqual(len(result['external_output_messages']), 0 if prefix == '5921c46f' else 1)
            self.assertEqual(result, inspect_routes(case['raw'], trace, list(reversed(legs)), observed))

    def test_historical_and_live_use_the_same_direct_transfer_rule(self):
        for prefix, amount in (('228e410a', '963786738041'), ('77530c9a', '43663451333')):
            trace = next(t for t in self.data if t.startswith(prefix))
            result = outcome(trace, self.data[trace])
            self.assertEqual(result['status'], 'supported', result)
            self.assertEqual(result['proof']['amount_raw'], amount)

    def test_mismatched_callback_cannot_be_classified_as_inert(self):
        case = self.data[self.direct]
        txs = tree_index(case['raw'], self.direct)
        notice = next(tx for tx in txs.values() if (tx.get('in_msg') or {}).get('op_code') == '0x7362d09c')
        notice['compute_phase']['skip_reason'] = 'cskip_bad_state'
        self.assertEqual(outcome(self.direct, case).get('category'), 'unsupported')
        notice['compute_phase']['skip_reason'] = 'cskip_no_gas'
        notice['in_msg']['bounce'] = True
        self.assertEqual(outcome(self.direct, case).get('category'), 'contradictory')

    def test_reissued_older_payload_is_a_new_observation(self):
        from economic_raw import archive_capture, replay
        trace = self.direct
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            first, _ = archive_capture(folder, trace, {'x': 1}, 20, None)
            second, _ = archive_capture(folder, trace, {'x': 2}, 20, first)
            latest, wrote = archive_capture(folder, trace, {'x': 1}, 20, second)
            self.assertTrue(wrote)
            self.assertEqual(latest['previous_digest'], second['digest'])
            self.assertEqual(replay(folder, {trace})[trace], latest)

    def test_queue_reserves_the_sixth_slot_for_a_due_retry(self):
        from economic_raw import select_queue
        direct = {
            'legacy': ({'claim': {'kind': 'transfer'}}, {'time': 1795091166}),
            'historical': ({'claim': None}, {'time': 1795085964}),
            'recent': ({'claim': None}, {'time': 1795881511}),
            'retry': ({'claim': None}, {'time': 1795086127}),
        }
        routes = {
            'ston': ([({}, {'time': 1795087600})], ['stonfi_v2'], 1795087600),
            'dedust': ([({}, {'time': 1795125026})], ['dedust_v2'], 1795125026),
        }
        pending = {'retry': {'at': 1795885000}}
        self.assertEqual(select_queue(direct, routes, {}, pending, {}, 1795885601),
                         ['legacy', 'historical', 'recent', 'ston', 'dedust', 'retry'])
        self.assertNotIn('retry', select_queue(direct, routes, {}, pending, {}, 1795885599))
