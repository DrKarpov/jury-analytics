import sys,unittest,tempfile
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
from wallet_deployment import activation,replay,code_observation,capture,validate_saved,persist_observation,evidence_path,BLOCKED_CODE

W='0:'+'ab'*32
def row(**updates):
    r={'tx':'11'*32,'lt':1,'before':'nonexist','after':'active','aborted':False,'alternate_success':True,
       'in':{'hash':'22'*32,'destination':W,'bounced':False},'code_after':'33'*32}
    return {**r,**updates}

class DeploymentTests(unittest.TestCase):
    def test_activation_requires_success_and_unique_transition(self):
        r=row()
        self.assertEqual(activation({'rows':[r]}),(r,None))
        self.assertEqual(activation({'rows':[row(aborted=True)]})[1],'activation_not_observed')
        self.assertEqual(activation({'rows':[r,row(lt=2)]})[1],'multiple_activations')
        self.assertEqual(activation({'rows':[row(before='frozen')]})[1],'unsupported_activation_status')
    def test_replay_requires_exact_checkpoint_row(self):
        r=row();raw={'center':{'transactions':[{'account_state_after':{'code_hash':'33'*32}}]},'alternate':{}}
        with patch('wallet_deployment.compare',return_value={**r,'lt':2}),patch('wallet_deployment.inspect_record') as inspect:
            with self.assertRaisesRegex(ValueError,'saved chain'):replay(W,r,raw)
            inspect.assert_not_called()
        with patch('wallet_deployment.compare',return_value=r),patch('wallet_deployment.inspect_record',return_value={'code_hash':'33'*32}) as inspect:
            self.assertEqual(replay(W,r,raw),{'code_hash':'33'*32})
            inspect.assert_called_once_with({'raw':raw},{'wallet':W,'message':r['in']['hash'],'recipient_tx':r['tx']})
    def test_code_observations_do_not_hide_gaps(self):
        r=row()
        result=code_observation({'rows':[r,row(code_after=None),row(code_after='44'*32),row(after='nonexist',code_after=None)],'complete':False},{'code_hash':'33'*32})
        self.assertEqual(result,{'active_rows':3,'different_code_rows':1,'missing_code_rows':1,'inactive_rows':1,'chain_complete':False})

    def test_fallback_replays_exact_account_row_without_splicing(self):
        r=row()
        calls=[]
        def center(ep,params):
            calls.append((ep,params))
            return {'transactions':[{'marker':ep}]}
        def alternate(ep,params):
            if '/messages/' in ep:return {'marker':'message'}
            return {'transactions':[{'marker':'account'}]}
        attempts=[]
        with patch('wallet_deployment.replay',side_effect=[ValueError('missing hash'),{'code_hash':'33'*32}]) as check:
            raw,initial=capture(W,r,center,alternate,attempts)
        self.assertEqual(initial,{'code_hash':'33'*32})
        self.assertEqual(raw,{'center':{'transactions':[{'marker':'transactions'}]},'alternate':{'marker':'account'}})
        self.assertEqual([x['method'] for x in attempts],['message','account_lt'])
        self.assertEqual(attempts[0]['error'],'missing hash')
        self.assertEqual(calls[1][1]['start_lt'],r['lt'])
        self.assertEqual(calls[1][1]['end_lt'],r['lt'])
        self.assertEqual(check.call_count,2)

    def test_missing_historical_code_is_not_treated_as_confirmed(self):
        r=row();raw={'center':{'transactions':[{'account_state_after':{'code_hash':None}}]},'alternate':{}}
        with patch('wallet_deployment.compare',return_value=r),patch('wallet_deployment.inspect_record') as inspect:
            with self.assertRaisesRegex(ValueError,'code_after hash missing'):replay(W,r,raw)
            inspect.assert_not_called()

    def test_persistent_checkpoint_replays_and_cannot_overwrite(self):
        r=row();raw={'center':{},'alternate':{}}
        initial={'code_hash':'33'*32}
        with tempfile.TemporaryDirectory() as d,patch('wallet_deployment.replay',return_value=initial) as check:
            folder=Path(d)
            record=persist_observation(folder,W,r,'tip','master',raw,initial,[],'matched')
            self.assertTrue(evidence_path(folder,W).exists())
            self.assertEqual(validate_saved(record,W,r,'tip','master'),'matched')
            with self.assertRaisesRegex(ValueError,'already exists'):
                persist_observation(folder,W,r,'tip','master',raw,initial,[],'matched')
            with self.assertRaisesRegex(ValueError,'identity mismatch'):
                validate_saved(record,W,{**r,'lt':2},'tip','master')
            with self.assertRaisesRegex(ValueError,'digest mismatch'):
                validate_saved({**record,'initial':{}},W,r,'tip','master')
            self.assertEqual(check.call_count,2)

    def test_blocked_checkpoint_does_not_promote_missing_code(self):
        r=row(code_after=None);raw={'center':{},'alternate':{}}
        with tempfile.TemporaryDirectory() as d,patch('wallet_deployment.replay',side_effect=ValueError(BLOCKED_CODE)):
            rec=persist_observation(Path(d),W,r,'tip','master',raw,None,[],'blocked_historical_code')
            self.assertEqual(validate_saved(rec,W,r,'tip','master'),'blocked_historical_code')
            with patch('wallet_deployment.replay',return_value={}):
                with self.assertRaisesRegex(ValueError,'unexpectedly verifies'):
                    validate_saved(rec,W,r,'tip','master')

    def test_batch_hash_capture_replays_real_activation(self):
        import gzip,json
        from wallet_deployment import capture_queued
        from provider import transactions_by_hash
        fixture=Path(__file__).parent/'fixtures'/'wallet-deployment-hash-batch.json.gz'
        cases=json.loads(gzip.decompress(fixture.read_bytes()))
        center_rows={x['row']['tx']:x['observation']['center']['transactions'][0] for x in cases}
        requested=[]
        def batch(endpoint, params):
            requested.append((endpoint, len(params['hash'])))
            return {'transactions':list(reversed(list(center_rows.values())))}
        cached=transactions_by_hash(batch, [x['row']['tx'] for x in cases])
        self.assertEqual(requested,[('transactions',2)])
        for case in cases:
            attempts=[]
            def alternate(endpoint, params):
                self.assertEqual(endpoint, 'blockchain/transactions/'+case['row']['tx'])
                return case['observation']['alternate']
            raw, verified=capture_queued(case['wallet'],case['row'],cached,
                                         lambda *_: self.fail('unexpected legacy lookup'),alternate,attempts)
            self.assertEqual(raw,case['observation'])
            self.assertEqual(verified,case['proof'])
            self.assertEqual(attempts[0]['method'],'transaction_hash_batch')

    def test_batch_disagreement_falls_back_to_original_capture(self):
        from wallet_deployment import capture_queued
        r=row()
        calls=[]
        def center(ep,params):
            calls.append(ep)
            return {'transactions':[{}]}
        def alternate(ep,params):
            return {}
        with patch('wallet_deployment.replay',side_effect=[ValueError('different row'),{}]):
            _, result=capture_queued(W,r,{r['tx']:{}},center,alternate,[])
        self.assertEqual(result,{})
        self.assertEqual(calls,['transactionsByMessage'])

    def test_exact_missing_code_observation_does_not_repeat_provider_requests(self):
        from wallet_deployment import capture_queued
        r=row(code_after=None)
        original={'account_state_after':{'code_hash':None}}
        for cached, method, expected_center_calls in (({r['tx']:original},'transaction_hash_batch',[]),
                                                      ({},'message',['transactionsByMessage'])):
            center_calls=[]
            alternate_calls=[]
            def center(ep,params):
                center_calls.append(ep)
                return {'transactions':[original]}
            def alternate(ep,params):
                alternate_calls.append(ep)
                return {'transaction':r['tx']}
            attempts=[]
            with patch('wallet_deployment.compare',return_value=r):
                with self.assertRaisesRegex(ValueError,BLOCKED_CODE):
                    capture_queued(W,r,cached,center,alternate,attempts)
            self.assertEqual(center_calls,expected_center_calls)
            self.assertEqual(len(alternate_calls),1)
            self.assertEqual([a['method'] for a in attempts],[method])
            self.assertEqual(attempts[-1]['error'],BLOCKED_CODE)

    def test_activation_queue_keeps_new_wallets_moving_during_retry_backoff(self):
        from wallet_deployment import deployment_queue
        failed, fresh, missing = 'failed', 'fresh', 'missing'
        rows=[(failed,row()),(fresh,row()),(missing,row(code_after=None))]
        retry={failed:{'at':400,'tx':rows[0][1]['tx']}}
        self.assertEqual([w for w,_ in deployment_queue(rows,retry,999)],[fresh,missing])
        self.assertEqual([w for w,_ in deployment_queue(rows,retry,1000)],[fresh,failed,missing])

    def test_legacy_budget_stop_is_eligible_for_the_next_slice(self):
        from wallet_deployment import deployment_queue
        waiting={'at':400,'tx':row()['tx'],'reason':'provider request budget exhausted'}
        self.assertEqual(deployment_queue([(W,row())],{W:waiting},401),[(W,row())])
