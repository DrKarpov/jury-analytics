import sys,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from continuation_store import cursor,apply,next_target,select_accounts,post_anchor_frontier,live_negative_focus,balance_priority
from genesis_checkpoint import ANCHOR

W='0:'+'ab'*32
def row(lt):
    return {'lt':lt,'tx':f'{lt:064x}','state_after':f'{lt:064x}'}
def base():
    first=row(1);return {'complete':True,'rows':[first],'prior':(1,first['tx'],first['state_after']),'head':'base'}
def rec(target,head='next'):
    return {'target':target,'digest':head,'observed_at':target+10,'raw':{'tip_center':{'transactions':[{}]},'tip_alternate':{'transactions':[{}]}}}
class PersistentContinuationTests(unittest.TestCase):
    def test_exhausting_local_budget_keeps_wallet_eligible_for_next_run(self):
        from tempfile import TemporaryDirectory

        from continuation_store import run
        from indexer import publish
        from provider import BUDGET_EXHAUSTED

        initial = base()
        initial['rows'][0].update(time=ANCHOR, **{'in':None, 'out':[], 'aborted':False, 'alternate_success':True})
        with TemporaryDirectory() as directory:
            store = Path(directory)
            (store/'genesis'/'v1').mkdir(parents=True)
            publish({'digest':'master'},store/'genesis'/'v1'/'master.json')
            publish({'cutoff':ANCHOR+10},store/'update-status.json')
            with patch('continuation_store.validate_master',return_value={}), \
                 patch('continuation_store.load_wallets',return_value={W:initial}), \
                 patch('continuation_store.graph',return_value=({W},{W},{},set())), \
                 patch('continuation_store.capture',side_effect=TimeoutError(BUDGET_EXHAUSTED)):
                status = run(store,limit=1)
            self.assertEqual(status['attempted_this_run'],1)
            self.assertEqual(status['stop_reason'],'budget')
            self.assertEqual(status['pending_failure_accounts'],0)

    def test_unified_frontier_nominates_only_uncovered_regular_wallets(self):
        from continuation_store import regular_frontier_weights

        legacy = [{'side':'incoming', 'message':'overlap', 'peer':'regular'}]
        upper = ANCHOR+100
        repair = {'target_timestamp':upper, 'tasks':[
            {'route':'refresh_regular_cursor', 'side':'incoming', 'message':'overlap', 'peer':'regular', 'time':upper-3},
            {'route':'start_regular_cursor', 'side':'incoming', 'message':'from-peer', 'peer':'new', 'time':upper-3},
            {'route':'refresh_regular_cursor', 'side':'outgoing', 'message':'to-peer', 'peer':'late', 'time':upper-3},
            {'route':'refresh_regular_cursor', 'side':'incoming', 'message':'covered', 'peer':'covered', 'time':upper-3},
            {'route':'refresh_regular_cursor', 'side':'outgoing', 'message':'foreign', 'peer':'foreign', 'time':upper-3},
            {'route':'refresh_peer_prefix', 'side':'outgoing', 'message':'peer-only', 'peer':'new', 'time':upper-3},
        ]}
        cursors = {w:{'tip_reached':True, 'target':upper-3} for w in ('covered', 'late')}
        eligible = {'regular', 'new', 'late', 'covered'}
        weights, added = regular_frontier_weights(legacy, repair, cursors, eligible, upper+1)
        self.assertEqual(weights, {'regular':1, 'new':1, 'late':1})
        self.assertEqual(added, {'new':1, 'late':1})
        self.assertEqual(regular_frontier_weights(legacy, repair, cursors, eligible, upper-1), ({'regular':1}, {}))

    def test_partial_page_continues_same_pinned_tip(self):
        c=cursor(base());target=ANCHOR+10
        with patch('continuation_store.replay',return_value=([row(2)],False)),patch('wallet_history.compare',return_value=row(3)):
            p=apply(c,rec(target),W,'master')
        self.assertFalse(p['tip_reached']);self.assertEqual(p['prefix']['prior'][0],2)
        self.assertEqual(next_target(p,target+100),target)
        with patch('continuation_store.replay',return_value=([row(3)],True)),patch('wallet_history.compare',return_value=row(3)):
            q=apply(p,rec(target,'next2'),W,'master')
        self.assertTrue(q['tip_reached']);self.assertEqual(q['new_rows'],[row(2),row(3)])
        self.assertEqual(q['prefix']['head'],'next2');self.assertEqual(next_target(q,target+100),target+100)
        self.assertIsNone(next_target(q,target))
    def test_target_and_tip_change_rejected(self):
        c=cursor(base());target=ANCHOR+10
        with patch('continuation_store.replay',return_value=([row(2)],False)),patch('wallet_history.compare',return_value=row(3)):
            p=apply(c,rec(target),W,'master')
        with self.assertRaisesRegex(ValueError,'unfinished pinned target'):
            apply(p,rec(target+1),W,'master')
        with patch('continuation_store.replay',return_value=([row(3)],True)),patch('wallet_history.compare',return_value=row(4)):
            with self.assertRaisesRegex(ValueError,'pinned tip changed'):
                apply(p,rec(target),W,'master')
    def test_completed_target_no_duplicate_or_rollback(self):
        c=cursor(base());target=ANCHOR+10
        with patch('continuation_store.replay',return_value=([],True)),patch('wallet_history.compare',return_value=row(1)):
            p=apply(c,rec(target),W,'master')
            with self.assertRaisesRegex(ValueError,'duplicate completed target'):
                apply(p,rec(target),W,'master')
        with self.assertRaisesRegex(ValueError,'target rollback'):
            apply(p,rec(target-1),W,'master')

    def test_refresh_slots_not_starved_by_unseen_accounts(self):
        target=ANCHOR+1000
        states={w:{'rows':[{'time':ANCHOR}]} for w in ('old','partial','new1','new2','new3','blocked')}
        cursors={'old':{'target':ANCHOR+1,'tip_reached':True,'last_observed_at':1,'pages':1},
                 'partial':{'target':ANCHOR+2,'tip_reached':False,'last_observed_at':2,'pages':1}}
        self.assertEqual(select_accounts(set(states),states,cursors,{'blocked':{'at':1000}},target,1200,4),
                         ['partial','new1','old','new2'])
        self.assertEqual(select_accounts({'old'},states,cursors,{},target,1200,4),['old'])
        self.assertEqual(select_accounts({'new1','new2'},states,cursors,{},target,1200,4),['new1','new2'])

    def test_frontier_reports_candidate_without_promoting_it(self):
        a,b,c=('0:'+x*64 for x in ('a','b','c'))
        msg={'hash':'11'*32,'source':a,'destination':b,'amount_raw':'10','bounced':False,'token_opcode':'0x178d4519'}
        s={'tx':'22'*32,'lt':10,'time':ANCHOR+1,'aborted':False,'alternate_success':True,'in':None,'out':[msg]}
        r={'tx':'33'*32,'lt':11,'time':ANCHOR+2,'aborted':False,'alternate_success':True,'in':msg,'out':[]}
        states={a:{'rows':[],'complete':True}}
        f=post_anchor_frontier(states,{a:{'new_rows':[s]}},{a})
        self.assertEqual(f['unmatched_post_anchor_outgoing'],1)
        self.assertEqual(f['peers_not_in_historical_graph'],1)
        self.assertEqual(f['edges'][0]['peer'],b)
        states[b]={'rows':[],'complete':True}
        f=post_anchor_frontier(states,{a:{'new_rows':[s]},b:{'new_rows':[r]}},{a})
        self.assertEqual(f['edges'],[])

    def test_frontier_priority_reserves_only_half_and_honors_backoff(self):
        target=ANCHOR+1000
        states={w:{'rows':[{'time':ANCHOR}]} for w in ('old','hot','hot2','new','blocked')}
        cursors={'old':{'target':ANCHOR+1,'tip_reached':True,'last_observed_at':1,'pages':1}}
        weights={'hot':10,'hot2':9,'blocked':100}
        self.assertEqual(select_accounts(set(states),states,cursors,{'blocked':{'at':1000}},target,1200,4,weights),
                         ['hot','hot2','old','new'])

    def test_negative_inbound_priority_uses_only_eligible_uncovered_peers(self):
        target=ANCHOR+1000
        hints=[{'peer':'need','time':ANCHOR+10},{'peer':'already','time':ANCHOR+10},
               {'peer':'future','time':target+1},{'peer':'unknown','time':ANCHOR+10},
               {'peer':'old','time':ANCHOR}]
        cursors={'already':{'target':ANCHOR+11,'tip_reached':True,'last_observed_at':1,'pages':1}}
        eligible={'need','already','future','old'}
        focus=live_negative_focus(hints,cursors,eligible,target)
        self.assertEqual(focus,{'need':1})
        states={w:{'rows':[{'time':ANCHOR}]} for w in eligible}
        self.assertEqual(select_accounts(eligible,states,cursors,{},target,1200,2,{'old':100},focus)[0],'need')

    def test_balance_priority_reserves_ordinary_slots_and_ignores_covered_hint(self):
        target=ANCHOR+1000
        rows=[{'wallet':'balance','difference_raw':'-10'},{'wallet':'covered','difference_raw':'90'},
              {'wallet':'foreign','difference_raw':'1000'}]
        cursors={'covered':{'target':target-10,'tip_reached':True,'last_observed_at':1,'pages':1}}
        eligible={'covered','balance','edge1','edge2','edge3','ordinary1','ordinary2'}
        focus=balance_priority(rows,target-20,cursors,eligible,target)
        self.assertEqual(focus,{'balance':10})
        states={w:{'rows':[{'time':ANCHOR}]} for w in eligible}
        selected=select_accounts(eligible,states,cursors,{},target,1200,6,
                                 {'edge1':3,'edge2':2,'edge3':1},{},focus)
        self.assertEqual(selected[:4],['edge1','edge2','edge3','balance'])
        self.assertEqual(len(selected),6)
        self.assertTrue(any(w.startswith('ordinary') for w in selected))

    def test_holder_sender_priority_uses_existing_closure_lane(self):
        target=ANCHOR+1000
        states={w:{'rows':[{'time':ANCHOR}]} for w in ('sender','edge','ordinary1','ordinary2')}
        selected=select_accounts(set(states),states,{}, {},target,1200,4,{'edge':100},{},{},{'sender':1})
        self.assertEqual(selected[:2],['sender','edge'])
        self.assertEqual(len(selected),4)
