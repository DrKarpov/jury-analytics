import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from economic_backfill import capture, plan_record
from economic_raw import replay
from indexer import publish

A, B, CONTRACT = 'a' * 64, 'b' * 64, 'c' * 64


class EconomicBackfillTests(unittest.TestCase):
    def test_moon_market_routes_enter_raw_queue_without_provider_claim(self):
        from dex_settlement import MOON_JURY_POOL
        from economic_raw import candidates, select_queue
        row={'tx':A,'time':1796037092,'source':'0:'+'f'*64,'destination':MOON_JURY_POOL}
        movement={'trace':B,'index_tx':A,'sender_tx':A,'movement_id':CONTRACT,
                  'status':'delivery_bound_no_economic_claim','claim':None}
        history=SimpleNamespace(traces={B:[row]},events={})
        direct,routes=candidates([movement],history)
        self.assertFalse(direct)
        self.assertEqual(routes[B][1],['moon_clmm'])
        self.assertEqual(select_queue(direct,routes,{},{},{},1796037192),[B])
        _, without_delivery=candidates([],history)
        self.assertEqual(without_delivery[B],([],['moon_clmm'],row['time']))
        self.assertEqual(select_queue({},without_delivery,{},{},{},1796037192),[B])

    def test_replay_without_acquisition_has_stable_report(self):
        from economic_raw import run
        def offline(*_):
            self.fail('archive replay requested the provider')
        with tempfile.TemporaryDirectory() as d:
            with patch('economic_raw.time.monotonic', side_effect=[1.0, 2.0]):
                first = run(Path(d), [], None, {}, fetch=offline, limit=0)
            with patch('economic_raw.time.monotonic', side_effect=[3.0, 5.0]):
                second = run(Path(d), [], None, {}, fetch=offline, limit=0)
        self.assertEqual(first, second)
        self.assertEqual(first['acquisition']['elapsed_seconds'], 0)

    def test_interruption_keeps_raw_evidence_and_retries_next_trace(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            publish(plan_record(A, 1795884623, [(A, None), (B, None)], []), folder / 'backfill-plan.json')
            def fail_after_one(endpoint, params):
                if endpoint.endswith(B):
                    raise OSError('provider unavailable')
                return {'endpoint': endpoint}
            first = capture(folder, tonapi=fail_after_one)
            self.assertEqual((first['raw_responses'], first['raw_attempts']), (1, 2))
            self.assertEqual(set(replay(folder, {A, B})), {A})
            second = capture(folder, tonapi=lambda endpoint, params: {'endpoint': endpoint})
            self.assertEqual((second['raw_responses'], second['raw_attempts']), (1, 1))
            self.assertEqual(set(replay(folder, {A, B})), {A, B})

    def test_incomplete_contract_batch_is_saved_and_missing_hash_retried(self):
        from dex_history import load_history
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            publish(plan_record(A, 1795884623, [], [CONTRACT, B]), folder / 'backfill-plan.json')
            first = capture(folder, toncenter=lambda endpoint, params: {'transactions': [{'hash': CONTRACT}]})
            self.assertEqual(first['missing_contract_rows'], 1)
            self.assertEqual(set(load_history(folder)), {CONTRACT})
            second = capture(folder, toncenter=lambda endpoint, params: {'transactions': [{'hash': B}]})
            self.assertEqual(second['contract_rows'], 1)
            self.assertEqual(set(load_history(folder)), {B, CONTRACT})

    def test_404_does_not_block_unrelated_raw_requests(self):
        from urllib.error import HTTPError
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            publish(plan_record(A, 1795884623, [(A, None), (B, None)], []), folder / 'backfill-plan.json')
            def absent(endpoint, params):
                if endpoint.endswith(A):
                    raise HTTPError(endpoint, 404, 'not found', None, None)
                return {'endpoint': endpoint}
            result = capture(folder, tonapi=absent)
            self.assertEqual(result['unavailable_traces'], 1)
            self.assertEqual(set(replay(folder, {A, B})), {B})
            follow_up = capture(folder, tonapi=lambda *_: self.fail('identity is under retry backoff'))
            self.assertEqual(follow_up['raw_attempts'], 0)
