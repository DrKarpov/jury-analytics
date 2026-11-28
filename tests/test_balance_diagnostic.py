import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from balance_diagnostic import compare_nets,coverage_targets,previous_discrepancies
from genesis_checkpoint import signed
from indexer import MASTER
A='0:'+'a'*64
B='0:'+'b'*64
C='0:'+'c'*64
def record():
    return signed({'version':1,'token':MASTER,'observation':{'started_at':100,'observed_at':105,
         'supply_raw':'10','owner_count':2,'wallet_count':2,
         'owners':[{'owner':A,'balance_raw':'6'},{'owner':B,'balance_raw':'4'}],
         'wallets':[{'wallet':A,'owner':A,'balance_raw':'6'},{'wallet':B,'owner':B,'balance_raw':'4'}]}})
class BalanceDiagnosticTests(unittest.TestCase):
    def test_distinct_scope_and_wallet_census(self):
        r=record();x=compare_nets({A:'6',C:'4'},{A:99,C:90},r,{'last_valid_digest':r['digest']},99)
        self.assertEqual(x['status'],'compared_distinct_temporal_scopes')
        self.assertEqual(x['comparison_counts'],{'equal_observed_net':1,'positive_holder_not_in_journal':1,'journal_nonzero_holder_absent':1})
        self.assertEqual(x['total_absolute_difference_raw'],'8')
        self.assertEqual(x['positive_holders_cursor_at_journal_cutoff'],1)
    def test_legacy_and_missing(self):
        r=record();del r['observation']['wallets'];r=signed({k:v for k,v in r.items() if k!='digest'})
        self.assertEqual(compare_nets({}, {},r,{'last_valid_digest':r['digest']},99)['status'],'legacy_holder_observation_without_wallets')
        self.assertEqual(compare_nets({}, {},None,{},99)['status'],'holder_observation_missing')
    def test_no_coverage_credit_for_unfinished_or_excluded_peer(self):
        self.assertEqual(coverage_targets({A:{'complete':True,'rows':[1]}},{A:{'tip_reached':False,'target':10}},
            {B:{'tip_reached':True,'target':12},C:{'tip_reached':True,'target':15}},[B],5),{A:5,B:12})

    def test_previous_diagnostic_binding_and_stale_status(self):
        import tempfile
        from indexer import publish
        with tempfile.TemporaryDirectory() as d:
            store=Path(d);folder=store/'continuation'/'v1';folder.mkdir(parents=True)
            r=record();x=compare_nets({A:'6',C:'4'},{A:99},r,{'last_valid_digest':r['digest'],'status':'observations_match'},99)
            ledger=signed({'master_digest':'md','target_timestamp':99})
            balance=signed({**x,'master_digest':'md','target_timestamp':99,'ledger_digest':ledger['digest']})
            unified=signed({'master_digest':'md','target_timestamp':99,'ledger_digest':ledger['digest'],
                            'balance_diagnostic_digest':balance['digest']})
            for name,value in [('ledger-status.json',ledger),('balance-diagnostic.json',balance),('unified-status.json',unified)]:
                publish(value,folder/name)
            hints,stamp=previous_discrepancies(store,'md',110)
            self.assertEqual(stamp,105)
            self.assertEqual(len(hints),2)
            with self.assertRaisesRegex(ValueError,'identity mismatch'):
                previous_discrepancies(store,'wrong',110)
            with self.assertRaisesRegex(ValueError,'identity mismatch'):
                previous_discrepancies(store,'md',98)
