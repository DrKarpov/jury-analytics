import sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from canonical_movements import Observations
from unified_shadow import add_peers,assert_preserved,frontier
from genesis_checkpoint import ANCHOR
A='0:'+'a'*64
B='0:'+'b'*64
M={'hash':'11'*32,'source':A,'destination':B,'amount_raw':'10','bounced':False,'token_opcode':'0x178d4519'}
S={'tx':'22'*32,'lt':10,'time':ANCHOR+1,'aborted':False,'alternate_success':True,'in':None,'out':[M]}
R={'tx':'33'*32,'lt':11,'time':ANCHOR+2,'aborted':False,'alternate_success':True,'in':M,'out':[]}
class UnifiedTests(unittest.TestCase):
    def test_peer_prefix_closes_frontier_and_duplicates_do_not_double_count(self):
        o=Observations();o.ingest([(A,S)])
        before=o.project({A})
        self.assertEqual(len(frontier(o,{A})),1)
        inc,conf=add_peers(o,{B:{'rows':[R]}},{B:{'new_rows':[R]}})
        self.assertEqual((inc,conf),([B],{}))
        after=o.project({A});assert_preserved(before,after)
        self.assertEqual(after['matched_deliveries'],1)
        self.assertEqual(frontier(o,{A}),[])
    def test_conflicting_prefix_excluded_as_unit(self):
        o=Observations();o.ingest([(A,S),(B,R)])
        before=o.project({A})
        inc,conf=add_peers(o,{B:{'rows':[{**R,'lt':12}]}},{})
        self.assertEqual(inc,[]);self.assertIn(B,conf)
        self.assertEqual(o.project({A}),before)
    def test_cannot_remove_existing_movement(self):
        o=Observations();o.ingest([(A,S),(B,R)])
        with self.assertRaisesRegex(ValueError,'changed existing movement'):
            assert_preserved(o.project({A}),{'events':[]})

    def test_both_cursor_sources_get_attempts_under_full_queue(self):
        from unified_shadow import cursor_work
        peer=[('p1',1),('p2',2),('p3',3)]
        holder=[('h1',9),('h2',10)]
        self.assertEqual(list(cursor_work(peer,holder))[:4],
                         [('peer','p1'),('holder','h1'),('peer','p2'),('holder','h2')])
        self.assertEqual(list(cursor_work(peer,[])),[('peer','p1'),('peer','p2'),('peer','p3')])
        self.assertEqual(next(cursor_work(peer,[('old',0)])),('holder','old'))

    def test_coverage_uses_best_included_cursor_and_excludes_conflicts(self):
        from unified_shadow import verified_cursors
        reached={'tip_reached':True,'target':90,'last_observed_at':10}
        unfinished={'tip_reached':False,'target':100,'last_observed_at':15}
        excluded={'tip_reached':True,'target':105,'last_observed_at':20}
        self.assertEqual(verified_cursors(([A],{A:reached}),([A],{A:unfinished}),([],{A:excluded})),
                         {A:reached})
