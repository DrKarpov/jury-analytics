import sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from counterpart_discovery import counterpart,fetch
from genesis_checkpoint import ANCHOR

A='0:'+'a'*64
B='0:'+'b'*64
M={'hash':'11'*32,'source':A,'destination':B,'amount_raw':'10','bounced':False,'token_opcode':'0x178d4519'}
S={'tx':'22'*32,'lt':10,'time':ANCHOR+1,'aborted':False,'alternate_success':True,'in':None,'out':[M]}
R={'tx':'33'*32,'lt':11,'time':ANCHOR+2,'aborted':False,'alternate_success':True,'in':M,'out':[]}
def edge(side):
    row,w,peer=(S,A,B) if side=='outgoing' else (R,B,A)
    return {'side':side,'message':M['hash'],'wallet':w,'peer':peer,'transaction':row['tx'],'lt':str(row['lt']),
            'time':row['time'],'amount_raw':M['amount_raw']}
RAW={'center':{'transactions':[{}]},'alternate':{}}
class CounterpartTests(unittest.TestCase):
    def test_batched_locations_and_wallet_rows_use_exact_hashes(self):
        from counterpart_discovery import CounterpartBatch
        from provider import address
        import base64

        one = edge('outgoing')
        two = {**one, 'message': '44'*32}
        received = []
        for item, tx, lt in ((one, '55'*32, '13'), (two, '66'*32, '27')):
            received.append({'hash': tx, 'account': B, 'lt': lt,
                             'in_msg': {'hash': item['message']}})
        calls = []

        def center(endpoint, params):
            calls.append(('center', endpoint, params['direction']))
            self.assertEqual({base64.b64decode(value).hex() for value in params['msg_hash']},
                             {one['message'], two['message']})
            return {'transactions': list(reversed(received))}

        def alternate(endpoint, params):
            calls.append(('alternate', endpoint, params))
            self.assertEqual(address(endpoint.split('/')[2]), B)
            return {'transactions': [dict(received[0]), {'hash': '99'*32, 'lt': '20', 'account': {'address': B}},
                                     {**received[1], 'hash': '77'*32}]}

        def alternate_with_exact_fallback(endpoint, params):
            if endpoint == 'blockchain/messages/'+two['message']+'/transaction':
                calls.append(('exact', endpoint, params))
                return received[1]
            return alternate(endpoint, params)

        batch = CounterpartBatch([one, two], center, alternate_with_exact_fallback)
        self.assertEqual(batch.fetch(one), {'center': {'transactions': [received[0]]}, 'alternate': received[0]})
        self.assertEqual(batch.fetch(two), {'center': {'transactions': [received[1]]}, 'alternate': received[1]})
        self.assertEqual([call[0] for call in calls], ['center', 'alternate', 'exact'])

    def test_ambiguous_locations_are_not_used_as_counterparts(self):
        from counterpart_discovery import CounterpartBatch

        first = edge('incoming')
        second = {**first, 'message': '44'*32}
        a = {'hash': '55'*32, 'account': A, 'lt': '7', 'out_msgs': [{'hash': first['message']}]}
        b = {**a, 'hash': '66'*32, 'out_msgs': [{'hash': first['message']}, {'hash': second['message']}]}
        queries = []

        def center(endpoint, params):
            queries.append(params['msg_hash'])
            return {'transactions': [a,b]}

        def alternate(endpoint, params):
            self.assertEqual(endpoint, 'blockchain/transactions/'+b['hash'])
            return b

        batch = CounterpartBatch([first, second], center, alternate)
        with self.assertRaisesRegex(ValueError, 'not unique'):
            batch.fetch(first)
        self.assertEqual(batch.fetch(second), {'center': {'transactions': [b]}, 'alternate': b})
        self.assertEqual(len(queries), 1)

    def test_both_directions(self):
        for side,known,other in [('outgoing',S,R),('incoming',R,S)]:
            with patch('counterpart_discovery.compare',return_value=other):
                self.assertEqual(counterpart(edge(side),known,RAW,ANCHOR+5),other)
    def test_reject_bad_counterpart(self):
        for other in ({**R,'in':{**M,'amount_raw':'9'}},{**R,'lt':10},{**R,'aborted':True},{**R,'time':ANCHOR+6}):
            with self.subTest(other=other),patch('counterpart_discovery.compare',return_value=other):
                with self.assertRaises(ValueError):counterpart(edge('outgoing'),S,RAW,ANCHOR+5)
    def test_endpoint_selection(self):
        calls=[]
        def c(ep,params):
            calls.append(('center',ep,params));return {'transactions':[{'hash':S['tx']}]}
        def a(ep,params):
            calls.append(('alternate',ep,params));return {}
        fetch(edge('incoming'),c,a)
        self.assertEqual(calls[0][2]['direction'],'out')
        self.assertEqual(calls[1][1],'blockchain/transactions/'+S['tx'])
        calls.clear();fetch(edge('outgoing'),c,a)
        self.assertEqual(next(x for x in calls if x[0]=='center')[2]['direction'],'in')
        self.assertEqual(next(x for x in calls if x[0]=='alternate')[1],'blockchain/messages/'+M['hash']+'/transaction')

    def test_previous_unified_frontier_supplies_edges_without_replacing_legacy(self):
        from counterpart_discovery import active_frontier
        from genesis_checkpoint import signed
        from tempfile import TemporaryDirectory
        from indexer import publish
        md='ff'*32
        bounds={'anchor':ANCHOR,'master_digest':md,'target_timestamp':ANCHOR+3}
        first={**edge('outgoing'),'peer_state':'historical_prefix_complete'}
        second=edge('incoming')
        snapshot=signed({**bounds,'version':1,'projection_digest':'00'*32,'edges':[edge('outgoing'),second]})
        status=signed({**bounds,'version':1,'projection_digest':snapshot['projection_digest'],
                       'frontier_digest':snapshot['digest']})
        with TemporaryDirectory() as d:
            folder=Path(d)
            publish(snapshot,folder/'unified-frontier.json')
            publish(status,folder/'unified-status.json')
            active,unified_keys=active_frontier(folder,[first],md,ANCHOR+5,{A,B},{A: {'complete':True}}, {})
            self.assertEqual(set(active),{'incoming-'+M['hash'],'outgoing-'+M['hash']})
            self.assertEqual(unified_keys,{'incoming-'+M['hash']})
            self.assertEqual(active['outgoing-'+M['hash']],first)
            publish(signed({**bounds,'version':1,'frontier_digest':'ff'*32,'projection_digest':snapshot['projection_digest']}),
                    folder/'unified-status.json')
            with self.assertRaisesRegex(ValueError,'unified frontier checkpoint'):
                active_frontier(folder,[first],md,ANCHOR+5,{A,B},{},{})

    def test_unified_counterpart_origin_is_replayed_from_raw_evidence(self):
        from counterpart_discovery import validate
        from genesis_checkpoint import signed
        md='ff'*32
        original=edge('outgoing')
        record=signed({'version':2,'anchor':ANCHOR,'master_digest':md,'edge':original,
                       'target':ANCHOR+5,'raw':RAW,'counterpart':R,'origin_raw':RAW})
        with patch('counterpart_discovery.compare',side_effect=[S,R]):
            self.assertEqual(validate(record,None,md),R)
        with patch('counterpart_discovery.compare',return_value={**S,'lt':100}):
            with self.assertRaisesRegex(ValueError,'known endpoint identity mismatch'):
                validate(record,None,md)

    def test_previous_unified_edge_already_closed_by_current_rows_is_skipped(self):
        from counterpart_discovery import active_frontier
        from genesis_checkpoint import signed
        from tempfile import TemporaryDirectory
        from indexer import publish
        md='ff'*32
        boundary={'version':1,'anchor':ANCHOR,'master_digest':md,'target_timestamp':ANCHOR+3,
                  'projection_digest':'00'*32}
        frontier=signed({**boundary,'edges':[edge('outgoing')]})
        with TemporaryDirectory() as d:
            folder=Path(d)
            publish(frontier,folder/'unified-frontier.json')
            publish(signed({**boundary,'frontier_digest':frontier['digest']}),folder/'unified-status.json')
            known={S['tx']:(A,S),R['tx']:(B,R)}
            self.assertEqual(active_frontier(folder,[],md,ANCHOR+5,{A,B},{},{},known), ({},set()))

    def test_real_counterpart_raw_replay_does_not_require_legacy_cursor(self):
        import gzip,json
        from counterpart_discovery import validate
        from genesis_checkpoint import signed
        fixture=Path(__file__).parent/'fixtures'/'frontier-prefix-evidence.json.gz'
        record=json.loads(gzip.decompress(fixture.read_bytes()))['counterpart']
        self.assertEqual(validate(record,None,record['master_digest']),record['counterpart'])
        bad=signed({**{key:value for key,value in record.items() if key!='digest'},
                    'edge':{**record['edge'],'amount_raw':str(int(record['edge']['amount_raw'])+1)}})
        with self.assertRaisesRegex(ValueError,'frontier message identity mismatch'):
            validate(bad,None,record['master_digest'])

    def test_block_facts_require_the_same_transaction_and_delivery_as_the_indexer(self):
        import gzip,json
        from counterpart_discovery import origin_row
        from signed_block_counterparts import records
        fixture=Path(__file__).parent/'fixtures'/'frontier-prefix-evidence.json.gz'
        saved=json.loads(gzip.decompress(fixture.read_bytes()))['counterpart']
        edge=saved['edge']; other=saved['counterpart']; tx=other['tx']; target=saved['target']
        raw=saved['raw']['center']['transactions'][0]
        verified={**other,'wallet':edge['peer'],'lt':str(other['lt']),'previous_lt':str(other['previous_lt'])}
        group={'master':{'seqno':raw['mc_block_seqno']},'block':raw['block_ref'],'transactions':[verified]}
        proof={'digest':'proof','groups':[group],'verified_transactions':1}
        task={'original_tx':edge['transaction'],'counterpart_tx':tx,'counterpart_wallet':edge['peer'],
              'counterpart_lt':verified['lt'],'side':edge['side'],'message':edge['message'],'amount_raw':edge['amount_raw']}
        plan={'digest':'source','target_timestamp':target,'counterparts':[task]}
        locations={'source_digest':'source','transactions':{tx:raw}}
        known={edge['transaction']:(edge['wallet'],origin_row(edge,saved['origin_raw']))}
        result,=records(proof,plan,locations,known,target).values()
        self.assertEqual(result['counterpart'],other)
        with self.assertRaisesRegex(ValueError,'frontier message identity mismatch'):
            records(proof,{**plan,'counterparts':[{**task,'amount_raw':'1'}]},locations,known,target)
        verified['state_before']='0'*64
        with self.assertRaisesRegex(ValueError,'indexer row differs from signed counterpart'):
            records(proof,plan,locations,known,target)
