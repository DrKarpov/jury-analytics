import sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from holder_discovery import candidate_proof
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
