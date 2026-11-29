import sys,unittest,tempfile,subprocess
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from live_pipeline import validate_status,classify,execute,replay_saved,STAGES
from genesis_checkpoint import signed
from indexer import publish
MD='master'
class PipelineTests(unittest.TestCase):
    def test_acquired_pages_are_checkpointed_before_unified_replay_can_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            store=Path(tmp)/'store';(store/'genesis'/'v1').mkdir(parents=True)
            archive=store/'continuation'/'v1'/'signed-blocks'/'archive'; archive.mkdir(parents=True)
            publish({'cutoff':12},store/'update-status.json')
            publish(signed({'test':True}),store/'genesis'/'v1'/'master.json')
            acquired=signed({'errors':[{'type':'TimeoutError'}]})
            calls=[]
            def runner(args,**_kwargs):
                calls.append(args)
                if args[0]!='bash':
                    raise subprocess.CalledProcessError(1,args)
            with patch('live_pipeline.git',return_value='head'),patch('live_pipeline.STAGES',STAGES[-1:]), \
                    patch('live_pipeline.capture_predecessors',return_value=acquired):
                with self.assertRaisesRegex(RuntimeError,'shadow stage failed.*unified'):
                    execute(store,Path(tmp)/'report.json',runner,signed_blocks=(archive.parent/'anchor',archive))
            self.assertEqual(calls[0][-1],'continuation/v1/signed-blocks/archive')
            self.assertIn('Checkpoint signed wallet predecessor evidence',calls[0])
            self.assertIn('--signed-blocks',calls[1])
    def test_reject_stale_and_wrong_dependency(self):
        base={'master_digest':MD,'target_timestamp':12,'frontier_digest':'a'}
        with self.assertRaisesRegex(ValueError,'target is stale'):
            validate_status('counterparts',signed(base),13,MD,{})
        with self.assertRaisesRegex(ValueError,'frontier mismatch'):
            validate_status('counterparts',signed(base),12,MD,{'accounts':{'frontier_digest':'b'}})
        self.assertEqual(validate_status('counterparts',signed(base),12,MD,{'accounts':{'frontier_digest':'a'}})['target_timestamp'],12)
    def test_backlog_is_not_silently_successful_or_a_crash(self):
        self.assertEqual(classify('master',{'target_reached':False,'pending_receipts':3},('pending_receipts',)),{'pending_receipts':3,'target_reached':False})
        self.assertEqual(classify('accounts',{'pending_failure_accounts':0},('pending_failure_accounts',)),{})

    def test_archive_replay_rejects_stale_upstream_before_starting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'genesis'/'v1').mkdir(parents=True)
            (root/'continuation'/'v1').mkdir(parents=True)
            master=signed({'test':True})
            publish(master,root/'genesis'/'v1'/'master.json')
            publish({'cutoff':12},root/'update-status.json')
            publish(signed({'master_digest':master['digest'],'target_timestamp':11}),root/'continuation'/'v1'/'status.json')
            with self.assertRaisesRegex(ValueError,'stage target is stale'):
                replay_saved(root,root/'report.json',lambda *_a,**_k:self.fail('started from a stale checkpoint'))
            self.assertFalse((root/'report.json').exists())
    def test_failure_stops_dependents_and_keeps_artifact(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);store=root/'store';(store/'genesis'/'v1').mkdir(parents=True);(store/'continuation'/'v1').mkdir(parents=True)
            publish({'cutoff':12},store/'update-status.json')
            publish(signed({'test':True}),store/'genesis'/'v1'/'master.json')
            calls=[]
            def runner(args,**kw):
                calls.append(args)
                raise subprocess.CalledProcessError(1,args)
            with patch('live_pipeline.git',return_value='head'):
                with self.assertRaisesRegex(RuntimeError,'downstream stages not executed'):
                    execute(store,root/'report.json',runner)
            import json
            result=json.loads((root/'report.json').read_text())
            self.assertEqual(len(calls),1)
            self.assertEqual(result['failed_stage'],'accounts')
            self.assertEqual(result['outcome'],'failed')
            self.assertFalse(result['all_stages_checkpointed'])
            self.assertFalse((store/'continuation'/'v1'/'pipeline-status.json').exists())
