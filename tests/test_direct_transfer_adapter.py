import sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from direct_transfer_adapter import verify,evaluate
S='1'*64
V='2'*64
T='3'*64
M='4'*64
A='0:'+'a'*64
B='0:'+'b'*64
W='0:'+'c'*64
Z='0:'+'d'*64
IDX={'tx':S,'source':A,'destination':B,'amount_raw':'10'}
MOVE={'sender_tx':S,'recipient_tx':V,'movement_id':M}
OBS={S:(W,{}),V:(Z,{'in':{'hash':M}})}
def msg(h,opcode):
    return {'hash':h,'msg_type':'int_msg','op_code':opcode,'bounced':False}
def tx(addr,outs,inbound=None):
    return {'account':{'address':addr},'success':True,'aborted':False,'out_msgs':outs,'in_msg':inbound}
class FakeGraph:
    def __init__(self,tree,t):
        first=msg('5'*64,'0x0f8a7ea5');second=msg(M,'0x178d4519')
        self.txs={T:tx(A,[first],{'msg_type':'ext_in_msg'}),S:tx(W,[second]),V:tx(Z,[])}
        self.children={T:[(S,first)],S:[(V,second)],V:[]}
        if tree=='extra':
            x='6'*64;m=msg('7'*64,'0x12345678')
            self.txs[x]=tx(B,[]);self.txs[V]['out_msgs']=[m];self.children[V]=[(x,m)];self.children[x]=[]
        if tree=='missing':self.txs[V]['out_msgs']=[msg('8'*64,'0x12345678')]
    def bind(self,indexed):return T,V,7
class DirectTransferAdapterTests(unittest.TestCase):
    def test_direct_shape_and_no_inferred_trade(self):
        with patch('direct_transfer_adapter.Graph',FakeGraph),patch('direct_transfer_adapter.normalized_agrees',return_value=True):
            x=verify('valid',T,IDX,MOVE,OBS)
        self.assertEqual(x['kind'],'direct_transfer_shape_supported')
        self.assertEqual(x['movement_id'],M)
    def test_unknown_extra_edges_and_incomplete_graph_stay_unresolved(self):
        with patch('direct_transfer_adapter.Graph',FakeGraph),patch('direct_transfer_adapter.normalized_agrees',return_value=True):
            for raw in ('extra','missing'):
                self.assertEqual(evaluate(raw,T,IDX,MOVE,OBS)['status'],'unresolved')
    def test_independent_endpoint_disagreement_stays_unresolved(self):
        with patch('direct_transfer_adapter.Graph',FakeGraph),patch('direct_transfer_adapter.normalized_agrees',return_value=False):
            self.assertEqual(evaluate('valid',T,IDX,MOVE,OBS)['status'],'unresolved')
