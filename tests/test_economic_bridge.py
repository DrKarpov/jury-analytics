import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from economic_bridge import bind
from genesis_checkpoint import ANCHOR
A='0:'+'a'*64
B='0:'+'b'*64
O='0:'+'c'*64
P='0:'+'d'*64
S='11'*32
R='22'*32
M='33'*32
T='44'*32
E={'id':M,'sender_tx':S,'recipient_tx':R,'source_wallet':A,'destination_wallet':B,
   'amount_raw':'10','recipient_time':ANCHOR+1}
ROWS={S:(A,{'lt':1,'time':ANCHOR,'aborted':False,'alternate_success':True,
              'in':{'token_opcode':'0x0f8a7ea5','bounced':False,'source':O,'destination':A,'amount_raw':'10'}}),
      R:(B,{'lt':2,'time':ANCHOR+1,'aborted':False,'alternate_success':True,'in':None})}
IDX={'tx':S,'trace':T,'lt':'1','time':ANCHOR,'source':O,'destination':P,'amount_raw':'10','aborted':False}
CLAIM={'id':'c','trace':T,'transfer_tx':S,'kind':'buy','wallet':P,'time':ANCHOR+1,
       'amount_raw':'10','quote_asset':'GRAM','quote_raw':'100','venue':'test'}
def run(events=None,transfers=None,projection=None,audit='match'):
    return bind(projection or {'events':[E]},ROWS,[IDX] if transfers is None else transfers,
                [CLAIM] if events is None else events,{T:'v'},{(T,'v'):{'status':audit}},ANCHOR+2)
class EconomicBridgeTests(unittest.TestCase):
    def test_exact_movement_binding_not_trade_verification(self):
        x=run();self.assertEqual(x['economic_claims_bound'],1)
        self.assertEqual(x['movement_status_counts'],{'bound_swap_claim_endpoint_audit_match':1})
        self.assertTrue(x['records'][0]['source_owner_request_agrees'])
        self.assertIn('not verified economic classification',x['scope'])
    def test_bad_amount_lt_and_duplicate_claims(self):
        for changed in ({**IDX,'lt':'3'},{**IDX,'amount_raw':'11'}):
            self.assertEqual(run(transfers=[changed])['movement_status_counts'],{'indexed_endpoint_conflict':1})
        self.assertEqual(run(events=[CLAIM,{**CLAIM,'id':'second'}])['movement_status_counts'],{'ambiguous_economic_claim':1})
        self.assertEqual(run(events=[{**CLAIM,'wallet':O}])['movement_status_counts'],{'economic_claim_conflict':1})
    def test_unresolved_quote_and_noncurrent_audit(self):
        self.assertEqual(run(events=[{**CLAIM,'quote_raw':'0','quote_asset':'UNKNOWN','quote_status':'unresolved'}])['movement_status_counts'],
                         {'bound_swap_claim_quote_unresolved':1})
        self.assertEqual(run(audit='mismatch')['movement_status_counts'],{'bound_swap_claim_endpoint_audit_not_matched':1})
    def test_both_endpoints_or_reused_index_do_not_double_count(self):
        other={**IDX,'tx':R,'lt':'2','time':ANCHOR+1}
        self.assertEqual(run(transfers=[IDX,other])['movement_status_counts'],{'ambiguous_indexed_endpoint':1})
        x=run(projection={'events':[E,{**E,'id':'55'*32}]})
        self.assertEqual(x['economic_claims_bound'],0)
        self.assertEqual(x['movement_status_counts'],{'ambiguous_indexed_endpoint':2})
    def test_transfer_claim_and_missing_classification(self):
        c={**CLAIM,'kind':'transfer','wallet':O,'destination':P}
        self.assertEqual(run(events=[c])['movement_status_counts'],{'bound_transfer_claim':1})
        self.assertEqual(run(events=[])['movement_status_counts'],{'delivery_bound_no_economic_claim':1})
        self.assertEqual(run(events=[],transfers=[])['movement_status_counts'],{'no_indexed_endpoint':1})
