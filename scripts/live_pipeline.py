"""Dependency-ordered shadow acquisition, checkpointing and timing.

A process failure stops downstream stages; expected bounded coverage gaps
remain explicit. This is orchestration, not a new classifier or ledger.
"""
import argparse,json,os,subprocess,sys,time
from pathlib import Path
from capture_signed_block_predecessors import capture as capture_predecessors
from genesis_checkpoint import checked,signed
from indexer import integer,publish
from recovery import read

HERE=Path(__file__).resolve().parent
# Each stage has a bounded provider budget and an independent wall timeout.
STAGES=(
    ('accounts','continuation_store.py',('--limit','20','--seconds','90'),125,
     'status.json',('accounts','status.json','frontier.json','pending.json'),('pending_failure_accounts',)),
    ('counterparts','counterpart_discovery.py',('--limit','40','--seconds','80'),110,
     'counterpart-status.json',('counterparts','counterpart-status.json','counterpart-pending.json'),('pending_failure_edges',)),
    ('peer_prefixes','peer_prefix.py',('--limit','8','--seconds','55','--activation-seconds','35'),110,
     'peer-status.json',('peer-prefixes','peer-activations','peer-status.json','peer-pending.json'),('pending_failure_peers',)),
    ('master','master_continuation.py',('--seconds','55'),80,
     'master/status.json',('master',),('pending_receipts',)),
    ('unified','unified_shadow.py',('--limit','6','--seconds','40','--raw-limit','20'),185,
     'unified-status.json',('peer-accounts','unified-status.json','unified-frontier.json','unified-pending.json','ledger-status.json','ledger-repair.json','execution-observations','execution-status.json','execution-pending.json','balance-diagnostic.json','holder-candidates','holder-prefixes','holder-accounts','holder-discovery-status.json','holder-discovery-pending.json','holder-cursor-pending.json','economic-status.json','economic-raw','master-wallet-prefixes','master-wallet-prefix-pending.json','master-wallet-accounts','master-wallet-cursor-pending.json'),('peer_pending_failures','holder_pending_failures','master_wallet_pending_failures','master_roots_without_rows')),
)

def require(ok,message):
    if not ok:raise ValueError(message)

def git(store,*args):
    return subprocess.check_output(['git','-C',str(store),*args],text=True,timeout=20).strip()

def validate_status(name,status,target,master_digest,completed):
    checked(status)
    require(status['master_digest']==master_digest,'stage master identity mismatch')
    if name!='peer_prefixes':
        require(integer(status['target_timestamp'])==target,'stage target is stale')
    if name=='counterparts':
        require(status['frontier_digest']==completed['accounts']['frontier_digest'],'counterpart frontier mismatch')
    if name=='peer_prefixes':
        require(status['counterpart_records']==completed['counterparts']['persisted_records'],'peer evidence census mismatch')
    if name=='unified':
        require(status['historical_and_regular_matched_deliveries']==completed['accounts']['combined_matched_deliveries'],'unified account count mismatch')
        require(status['master_target_reached']==completed['master']['target_reached'],'unified master target mismatch')
        require(status.get('peer_activation_states',0)==completed['peer_prefixes'].get('activation_recovery',{}).get('verified',0),
                'unified peer activation evidence census mismatch')
    if name!='counterparts':
        require(status.get('cold_replay_equal') is True,'stage replay not confirmed')
    return status


def validate_unified_dependencies(folder,status,target,md):
    ledger=checked(read(folder/'ledger-status.json'))
    require(ledger['master_digest']==md and ledger['target_timestamp']==target
            and ledger['digest']==status['ledger_digest']
            and ledger['combined']['projection_digest']==status['projection_digest']
            and ledger['duplicate_reverse_replay_equal'] and ledger['historical_postings_preserved'],
            'unified ledger dependency mismatch')
    repair=checked(read(folder/'ledger-repair.json'))
    require(repair['master_digest']==md and repair['target_timestamp']==target
            and repair['digest']==status['ledger_repair_digest']
            and repair['ledger_digest']==ledger['digest']
            and len(repair['tasks'])==sum(ledger['combined']['unresolved_counts'].values()),
            'ledger repair dependency mismatch')
    execution=checked(read(folder/'execution-status.json'))
    require(execution['master_digest']==md and execution['target_timestamp']==target
            and execution['digest']==status['execution_digest'] and execution['ledger_digest']==ledger['digest']
            and execution['repair_digest']==repair['digest'] and execution['cold_replay_equal']
            and execution['candidate_message_observations']==repair['route_counts'].get('inspect_raw_execution_and_state',0),
            'execution evidence dependency mismatch')
    balance=checked(read(folder/'balance-diagnostic.json'))
    require(balance['master_digest']==md and balance['target_timestamp']==target
            and balance['ledger_digest']==ledger['digest'] and balance['digest']==status['balance_diagnostic_digest'],
            'balance diagnostic dependency mismatch')
    discovery=checked(read(folder/'holder-discovery-status.json'))
    require(discovery['master_digest']==md and discovery['target_timestamp']==target
            and discovery['digest']==status['holder_discovery_digest']
            and discovery['projection_digest']==status['projection_digest']
            and discovery['cold_replay_equal'],'holder discovery dependency mismatch')
    economic=checked(read(folder/'economic-status.json'))
    require(economic['master_digest']==md and economic['target_timestamp']==target
            and economic['ledger_digest']==ledger['digest'] and economic['digest']==status['economic_digest']
            and economic['projection_digest']==status['projection_digest']
            and economic['movement_count']==ledger['combined']['paired_internal_deliveries']
            and economic['reverse_replay_equal'],'economic claim binding dependency mismatch')
    require(economic['raw_direct_transfer']['cold_replay_equal'],'raw economic adapter replay mismatch')


def replay_saved(store,report,runner=subprocess.run,*,signed_blocks=None):
    target=integer(read(store/'update-status.json')['cutoff'])
    master=checked(read(store/'genesis'/'v1'/'master.json'))
    md=master['digest']
    folder=store/'continuation'/'v1'
    completed={}
    for name,_,_,_,status_path,_,_ in STAGES[:-1]:
        completed[name]=validate_status(name,read(folder/status_path),target,md,completed)
    name,script,_,timeout,status_path,_,_=STAGES[-1]
    command=[sys.executable,'-u',str(HERE/script),'--store',str(store),'--replay-only']
    if signed_blocks:
        command.extend(['--signed-blocks',*map(str,signed_blocks)])
    runner(command,check=True,timeout=timeout)
    status=validate_status(name,read(folder/status_path),target,md,completed)
    validate_unified_dependencies(folder,status,target,md)
    result=signed({'version':1,'mode':'replay_only','target_timestamp':target,'master_digest':md,
                   'upstream_digests':{key:value['digest'] for key,value in completed.items()},
                   'unified_status_digest':status['digest'],'projection_digest':status['projection_digest'],
                   'ledger_digest':status['ledger_digest'],'economic_digest':status['economic_digest'],
                   'matched_deliveries':status['unified_matched_deliveries'],'frontier_edges':status['unified_frontier_edges']})
    report.parent.mkdir(parents=True,exist_ok=True)
    publish(result,report)
    print('LIVE REPLAY',json.dumps(result,sort_keys=True),flush=True)
    return result


def classify(name,status,failures):
    reasons={k:status[k] for k in failures if status.get(k)}
    if status.get('stop_reason'):reasons['stop_reason']=status['stop_reason']
    if status.get('capture_failure'):reasons['capture_failure']=status['capture_failure']
    if name=='peer_prefixes' and status.get('activation_recovery',{}).get('failures'):
        reasons['peer_activation_failures']=status['activation_recovery']['failures']
    if name=='master' and not status['target_reached']:reasons['target_reached']=False
    if name=='unified' and status.get('peer_projection_conflicts'):reasons['peer_projection_conflicts']=status['peer_projection_conflicts']
    master_conflicts = status.get('master_wallet_prefixes', {}).get('projection_conflicts')
    if name == 'unified' and master_conflicts:
        reasons['master_wallet_projection_conflicts'] = master_conflicts
    counterpart_conflicts = status.get('counterpart_prefix_extensions', {}).get('conflicts')
    if name == 'unified' and counterpart_conflicts:
        reasons['counterpart_prefix_conflicts'] = counterpart_conflicts
    return reasons

def execute(store,report,runner=subprocess.run,*,signed_blocks=None):
    store=store.resolve();report=report.resolve();report.parent.mkdir(parents=True,exist_ok=True)
    if signed_blocks:
        anchor,archive=(directory.resolve() for directory in signed_blocks)
        archive_path=str(archive.relative_to(store))
    target=integer(read(store/'update-status.json')['cutoff'])
    master=checked(read(store/'genesis'/'v1'/'master.json'));md=master['digest']
    source=git(HERE.parent,'rev-parse','HEAD');base=git(store,'rev-parse','HEAD')
    folder=store/'continuation'/'v1'
    started=time.monotonic()
    entries=[];completed={};fatal=None
    def report_now():
        status={'version':1,'source_sha':source,'data_start_sha':base,'target_timestamp':target,'master_digest':md,
                'run_id':os.environ.get('GITHUB_RUN_ID'),'event':os.environ.get('EVENT_NAME'),
                'elapsed_seconds':round(time.monotonic()-started,3),'stages':entries,
                'failed_stage':fatal,'all_stages_checkpointed':len(completed)==len(STAGES) and fatal is None,
                'scope':'operational stage execution and integrity checks; not proof of complete coverage or production readiness'}
        status['degraded_stages']=[x['stage'] for x in entries if x['outcome']=='checkpointed_degraded']
        status['outcome']='failed' if fatal else 'running' if len(completed)!=len(STAGES) else 'degraded' if status['degraded_stages'] else 'checkpointed'
        publish(signed(status),report)
        return status
    report_now()
    for name,script,args,timeout,status_path,paths,failures in STAGES:
        stage_start=time.monotonic()
        before=git(store,'rev-parse','HEAD')
        item={'stage':name,'data_before':before,'outcome':'running'}
        entries.append(item);report_now()
        try:
            command=[sys.executable,'-u',str(HERE/script),'--store',str(store),*args]
            checkpoint_paths=['continuation/v1/'+path for path in paths]
            acquisition=None
            if name=='unified' and signed_blocks:
                command.extend(['--signed-blocks',str(anchor),str(archive)])
                acquisition=capture_predecessors(archive,35,master_digest=md,cutoff=target)
                if acquisition:
                    runner(['bash',str(HERE/'checkpoint.sh'),str(store),'Checkpoint signed wallet predecessor evidence',
                            archive_path],check=True,timeout=35)
                    item['predecessor_capture_digest']=acquisition['digest']
                checkpoint_paths.append(archive_path)
            runner(command,check=True,timeout=timeout)
            status=validate_status(name,read(folder/status_path),target,md,completed)
            if name=='unified':
                validate_unified_dependencies(folder,status,target,md)
            reasons=classify(name,status,failures)
            if acquisition:
                pending={key:acquisition[key] for key in ('remaining_pages','remaining_indexed_transactions','errors')
                         if acquisition.get(key)}
                if pending:
                    reasons['predecessor_capture']=pending
            runner(['bash',str(HERE/'checkpoint.sh'),str(store),'Checkpoint shadow pipeline: '+name,
                    *checkpoint_paths],check=True,timeout=35)
            item.update(outcome='checkpointed_degraded' if reasons else 'checkpointed',
                        data_after=git(store,'rev-parse','HEAD'),status_digest=status['digest'],degraded_reasons=reasons)
            completed[name]=status
        except (subprocess.SubprocessError,OSError,ValueError,KeyError,TypeError,AttributeError) as exc:
            fatal=name
            item.update(outcome='failed',error_type=type(exc).__name__,error=str(exc)[:240])
        item['elapsed_seconds']=round(time.monotonic()-stage_start,3)
        print('LIVE STAGE',json.dumps(item,sort_keys=True),flush=True)
        report_now()
        if fatal:break
    result=report_now()
    print('LIVE PIPELINE',json.dumps(result,sort_keys=True),flush=True)
    if fatal:raise RuntimeError('shadow stage failed; downstream stages not executed: '+fatal)
    # Publish only a fully executed dependency chain's operational report.
    # On failure, the artifact retains the error while earlier commits survive.
    publish(signed(result),folder/'pipeline-status.json')
    runner(['bash',str(HERE/'checkpoint.sh'),str(store),'Checkpoint shadow pipeline operational status',
            'continuation/v1/pipeline-status.json'],check=True,timeout=35)
    return result

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--store',type=Path,required=True)
    p.add_argument('--report',type=Path,required=True)
    p.add_argument('--replay-only',action='store_true',help='Replay unified projection from saved upstream checkpoints on a disposable checkout')
    p.add_argument('--signed-blocks',type=Path,nargs=2,metavar=('FINALITY_DIRECTORY','BLOCK_ARCHIVE'))
    a=p.parse_args()
    if a.replay_only:replay_saved(a.store,a.report,signed_blocks=a.signed_blocks)
    else:execute(a.store,a.report,signed_blocks=a.signed_blocks)
