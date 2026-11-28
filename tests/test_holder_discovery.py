import sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from holder_discovery import candidate_proof,inbound_sender_focus
from genesis_checkpoint import ANCHOR,signed
from indexer import MASTER
W='0:'+'a'*64
O='0:'+'b'*64
ROW={'tx':'11'*32,'lt':10,'time':ANCHOR+1}
def candidate():
    h=signed({'version':1,'token':MASTER,'observation':{'started_at':ANCHOR+10,'observed_at':ANCHOR+11,
        'supply_raw':'1','owner_count':1,'wallet_count':1,'owners':[{'owner':O,'balance_raw':'1'}],
        'wallets':[{'wallet':W,'owner':O,'balance_raw':'1'}]}})
    return signed({'version':1,'master_digest':'md','wallet':W,'target':ANCHOR+5,'holder':h,
        'holder_wallet':h['observation']['wallets'][0],'tip':ROW,
        'raw':{'center':{'transactions':[{}]},'alternate':{'transactions':[{}]}}})
class HolderDiscoveryTests(unittest.TestCase):
    def test_holder_nomination_pins_exact_tip_without_root(self):
        c=candidate()
        with patch('holder_discovery.compare',return_value=ROW):
            p=candidate_proof(c,'md')
        self.assertEqual(p,{'digest':c['digest'],'edge':{'peer':W},'counterpart':ROW,'target':ANCHOR+5})
    def test_wrong_tip_or_identity_rejected(self):
        c=candidate()
        with self.assertRaisesRegex(ValueError,'identity mismatch'):
            candidate_proof(c,'wrong')
        with patch('holder_discovery.compare',return_value={**ROW,'time':ANCHOR+6}):
            with self.assertRaisesRegex(ValueError,'tip mismatch'):
                candidate_proof(c,'md')

    def test_inbound_sender_focus_requires_exact_message_and_coverage(self):
        m={'hash':'33'*32,'source':O,'destination':W,'token_opcode':'0x178d4519',
           'bounced':False,'amount_raw':'1000000000'}
        recv={**ROW,'aborted':False,'alternate_success':True,'in':m}
        send={'lt':9,'aborted':False,'alternate_success':True,'out':[m]}
        bases={W:{'rows':[recv]}}
        states={O:{'rows':[]}}
        focus,counts=inbound_sender_focus(bases,{},states,{}, {O},ANCHOR+5)
        self.assertEqual(focus,{O:1})
        self.assertEqual(counts,{'sender_requires_catchup':1})
        focus,counts=inbound_sender_focus(bases,{},states,{O:{'new_rows':[send],
             'target':ANCHOR+5,'tip_reached':True}}, {O},ANCHOR+5)
        self.assertFalse(focus)
        self.assertEqual(counts,{'sender_message_already_observed':1})
        focus,counts=inbound_sender_focus(bases,{},states,{O:{'new_rows':[],
             'target':ANCHOR+5,'tip_reached':True}}, {O},ANCHOR+5)
        self.assertFalse(focus)
        self.assertEqual(counts,{'sender_covered_without_matching_message':1})
        focus,counts=inbound_sender_focus(bases,{},states,{},set(),ANCHOR+5)
        self.assertFalse(focus)
        self.assertEqual(counts,{'sender_outside_regular_eligible':1})
