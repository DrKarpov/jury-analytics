import sys
import tempfile
import unittest
from http.client import RemoteDisconnected
from pathlib import Path
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from boundary_account_state import WALLET_CODE
from capture_wallet_code import provider_backoff
from genesis_checkpoint import signed
from indexer import digest, publish
from reconcile_wallet_code_archive import reconcile


class WalletArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.archive = Path(temporary.name)
        wallet = '0:'+'a'*64
        self.wallet = wallet
        self.child = self.archive/wallet.replace(':','_')
        self.child.mkdir()
        self.queue = signed({'historical_cutoff': 1795796649, 'master_digest': 'master',
                             'intervals': [{'master_seqno': 7, 'wallets': {wallet: ['tail','middle','old']}}]})
        self.tip = {'tx': 'tail', 'lt': 3, 'state_after': 'three'}
        self.boundary = signed({'wallet_tips': {wallet: self.tip}})
        rows = [{'tx': 'old', 'lt': 1, 'state_after': 'one', 'previous_tx': None,
                 'previous_lt': 0, 'state_before': 'zero', 'target': True},
                {'tx': 'middle', 'lt': 2, 'state_after': 'two', 'previous_tx': 'old',
                 'previous_lt': 1, 'state_before': 'one', 'target': True},
                {'tx': 'tail', 'lt': 3, 'state_after': 'three', 'previous_tx': 'middle',
                 'previous_lt': 2, 'state_before': 'two', 'target': True}]
        plan = signed({'wallet': wallet, 'boundary_digest': self.boundary['digest'], 'rows': rows})
        page = signed({'plan_digest': plan['digest'], 'previous_digest': None, 'transactions': [{},{}]})
        self.result = {'plan_digest': plan['digest'], 'page_digest': page['digest'],
                       'previous_digest': None, 'transactions': 2, 'recovered': ['tail'], 'unresolved': ['middle'],
                       'next': {'tx': 'old', 'lt': '1', 'state': 'one'}, 'finality_digest': 'boundary-proof',
                       'code_hash': WALLET_CODE, 'exact': 1, 'targets_only': True}
        self.save_report(self.result)
        publish(plan, self.child/'plan.json')
        publish(page, self.child/'page-000000.json')
        publish(signed({'queue_digest': self.queue['digest'], 'verified': []}), self.archive/'shard-snapshot.json')
        publish(signed({'queue_digest': self.queue['digest'], 'shard_results_digest': digest([]),
                        'boundary_digest': self.boundary['digest']}), self.archive/'queue.json')

    def save_report(self, values):
        report = signed(values)
        publish(report, self.child/'report-000000.json')
        publish(signed({'plan_digest': report['plan_digest'], 'pages': 1,
                        'report_digest': report['digest'], 'verified': report['recovered']}),
                self.child/'progress.json')

    def test_keeps_unvisited_rows_out_of_the_fallback_queue(self):
        summary, fallback = reconcile(self.queue,self.archive,self.boundary)
        self.assertEqual((summary['verified_by_account_pages'],summary['unvisited'],summary['state_mismatches']),
                         (1,1,1))
        self.assertEqual(fallback['intervals'],[{'master_seqno': 7,'wallets': {self.wallet: ['middle']}}])

    def test_report_cannot_mark_a_later_page_as_verified(self):
        self.save_report({**self.result,'recovered': ['old']})
        with self.assertRaisesRegex(ValueError, 'does not partition'):
            reconcile(self.queue,self.archive,self.boundary)

    def test_provider_backoff_respects_retry_after_and_leaves_individual_errors_local(self):
        url = 'https://tonapi.io/v2/example'
        self.assertEqual(provider_backoff(HTTPError(url,429,'limited',{'Retry-After':'90'},None)),90)
        self.assertEqual(provider_backoff(RemoteDisconnected()),30)
        self.assertIsNone(provider_backoff(HTTPError(url,404,'missing',{},None)))
