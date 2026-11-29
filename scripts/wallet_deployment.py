"""Inspect historical deployment transactions of linked JURY accounts.
Bounded capture; raw observations must replay against saved account rows.
"""
import argparse,base64,json,time
from collections import Counter,defaultdict
from functools import partial
from pathlib import Path
from genesis_checkpoint import ANCHOR,validate_master,validate_receipt,signed,checked
from indexer import integer,publish
from provider import BUDGET_EXHAUSTED,request,tonapi_request,paired,transactions_by_hash
from recovery import read
from wallet_history import load_wallets,graph,compare,successful
from wallet_stateinit import require,inspect_record

BLOCKED_CODE='activation historical code_after hash missing'

def activation(state):
    rows=state.get('rows',[])
    if not rows:return None,'chain_not_scanned'
    active=[r for r in rows if r['before']!='active' and r['after']=='active' and successful(r)]
    if not active:return None,'activation_not_observed'
    if len(active)!=1:return None,'multiple_activations'
    r=active[0]
    if r['before'] not in ('nonexist','uninit'):return None,'unsupported_activation_status'
    m=r['in']
    if not m or m['bounced'] is not False or m['destination'] is None:return None,'unsupported_activation_message'
    return r,None

def replay(wallet,row,raw):
    c=raw['center']['transactions'];a=raw['alternate']
    require(len(c)==1,'nonunique activation transaction')
    try:observed=compare(c[0],a,wallet)
    except (ValueError,KeyError,TypeError,AttributeError,IndexError) as e:
        raise ValueError('activation row replay: '+str(e)) from e
    require(observed==row,'activation differs from saved chain')
    require(successful(row) and row['before'] in ('nonexist','uninit') and row['after']=='active','not successful initial activation')
    require(row['in'] and row['in']['destination']==wallet and row['in']['bounced'] is False,'wrong activation message')
    proof={'wallet':wallet,'message':row['in']['hash'],'recipient_tx':row['tx']}
    c_after=c[0].get('account_state_after') or {}
    require(c_after.get('code_hash') is not None,BLOCKED_CODE)
    try:return inspect_record({'raw':raw},proof)
    except (ValueError,KeyError,TypeError,AttributeError,IndexError) as e:
        raise ValueError('activation StateInit: '+str(e)) from e

def capture(wallet,row,center,alternate,attempts):
    key=row['in']['hash'];enc=base64.b64encode(bytes.fromhex(key)).decode('ascii')
    c,a=paired(lambda:center('transactionsByMessage',{'msg_hash':enc,'direction':'in','limit':2}),
               lambda:alternate(f'blockchain/messages/{key}/transaction',{}))
    raw={'center':c,'alternate':a}
    attempts.append({'method':'message','raw':raw})
    try:return raw,replay(wallet,row,raw)
    except (ValueError,KeyError,TypeError,AttributeError,IndexError) as e:
        attempts[-1]['error']=str(e)
        if str(e)==BLOCKED_CODE:
            # The full compared row already matched, including the missing code hash.
            raise
        # Query the exact LT via the same account endpoints used in the
        # original chain traversal. Do not splice fields from different
        # responses or relax exact normalized row agreement.
        lt=row['lt']
        c,a=paired(lambda:center('transactions',{'account':wallet,'sort':'asc','limit':1,'start_lt':lt,'end_lt':lt}),
                   lambda:alternate(f'blockchain/accounts/{wallet}/transactions',{'sort_order':'asc','limit':1,'after_lt':lt-1,'before_lt':lt+1}))
        a_rows=a['transactions']
        require(len(a_rows)==1,'account fallback nonunique alternate transaction')
        raw={'center':c,'alternate':a_rows[0]}
        attempts.append({'method':'account_lt','raw':raw})
        try:return raw,replay(wallet,row,raw)
        except (ValueError,KeyError,TypeError,AttributeError,IndexError) as e:
            attempts[-1]['error']=str(e)
            raise

def capture_queued(wallet, row, batch, center, alternate, attempts):
    tx_id = row['tx']
    if tx_id in batch:
        try:
            raw = {
                'center': {'transactions': [batch[tx_id]]},
                'alternate': alternate('blockchain/transactions/' + tx_id, {}),
            }
            attempts.append({'method': 'transaction_hash_batch', 'raw': raw})
            return raw, replay(wallet, row, raw)
        except OSError as ex:
            if getattr(ex, 'code', None) != 404:
                raise
            attempts.append({'method': 'transaction_hash_batch', 'error': str(ex)})
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as ex:
            if not attempts:
                attempts.append({'method': 'transaction_hash_batch'})
            attempts[-1]['error'] = str(ex)
            if str(ex) == BLOCKED_CODE:
                raise
    return capture(wallet, row, center, alternate, attempts)


def code_observation(state,initial):
    # A state hash chain is not a complete proof of persistent data semantics.
    # Missing code or differing code is explicitly reported, never inferred.
    rows=state['rows'];expected=initial['code_hash']
    live=[r for r in rows if r['after']=='active']
    changes=sum(r.get('code_after') not in (None,expected) for r in live)
    missing=sum(r.get('code_after') is None for r in live)
    inactive=sum(r['after']!='active' for r in rows)
    return {'active_rows':len(live),'different_code_rows':changes,'missing_code_rows':missing,'inactive_rows':inactive,'chain_complete':state['complete']}

def evidence_path(folder,wallet):
    return folder/(wallet.replace(':','_')+'.json')

def validate_saved(record,wallet,row,tip_digest,master_digest):
    checked(record)
    require(record['version']==1 and record['anchor']==ANCHOR and record['master_digest']==master_digest
            and record['wallet']==wallet and record['activation']==row and record['chain_tip_digest']==tip_digest,
            'saved activation checkpoint identity mismatch')
    outcome=record['outcome']
    if outcome=='matched':
        require(replay(wallet,row,record['raw'])==record['initial'],'saved activation proof mismatch')
    elif outcome=='blocked_historical_code':
        require(row.get('code_after') is None,'blocked activation has observed code')
        try:replay(wallet,row,record['raw'])
        except ValueError as e:require(str(e)==BLOCKED_CODE,'saved blocked reason differs')
        else:raise ValueError('blocked activation unexpectedly verifies')
    else:raise ValueError('unsupported saved activation outcome')
    return outcome

def persist_observation(folder,wallet,row,tip_digest,master_digest,raw,initial,attempts,outcome):
    folder.mkdir(parents=True,exist_ok=True)
    path=evidence_path(folder,wallet)
    require(not path.exists(),'activation checkpoint already exists')
    record=signed({'version':1,'anchor':ANCHOR,'master_digest':master_digest,'wallet':wallet,'activation':row,
                   'chain_tip_digest':tip_digest,'raw':raw,'initial':initial,'attempts':attempts,'outcome':outcome})
    validate_saved(record,wallet,row,tip_digest,master_digest)
    publish(record,path)
    return record

def deployment_queue(remaining, failures, now):
    ready = [
        (wallet, row) for wallet, row in remaining
        if (wallet not in failures or failures[wallet].get('reason') == BUDGET_EXHAUSTED or
            now - failures[wallet]['at'] >= 600)
    ]
    return sorted(ready, key=lambda entry: (
        entry[1].get('code_after') is None, entry[0] in failures,
        failures.get(entry[0], {}).get('at', 0), entry[0],
    ))


def run(store,out,center=request,alternate=tonapi_request,limit=30,seconds=115,persist=False):
    require(1<=limit<=60 and 1<=seconds<=180,'invalid deployment audit budget')
    g=store/'genesis'/'v1';master=read(g/'master.json');messages=validate_master(master)
    roots=set();mint=defaultdict(list)
    for p in sorted((g/'receipts').glob('*.json')):
        record=read(p);proof=validate_receipt(record,messages[p.stem],master['digest'])
        if integer(proof['recipient_at'])>ANCHOR:continue
        roots.add(proof['wallet']);mint[proof['wallet']].append(inspect_record(record,proof))
    states=load_wallets(g/'wallet-history',master['digest'])
    linked,candidates,_,_=graph(states,roots)
    queue=[];unavailable=[];root_checks=[]
    for w in sorted(linked):
        state=states.get(w,{})
        if w in roots:
            ids={(x['owner_candidate'],x['master_candidate'],x['code_hash'],x['data_hash']) for x in mint[w]}
            require(len(ids)==1,'conflicting root StateInit identity')
            if state.get('rows'):
                root_checks.append({'wallet':w,**code_observation(state,mint[w][0])})
            continue
        row,why=activation(state)
        if why:unavailable.append({'wallet':w,'reason':why});continue
        queue.append((w,row))
    # Persistent evidence is bound to the immutable activation row and tip,
    # not to a mutable report or current balance. Revalidate on every run.
    folder=g/'wallet-deployment'/'observations'
    saved={};blocked={};remaining=[]
    for wallet,row in queue:
        path=evidence_path(folder,wallet)
        if persist and path.exists():
            record=read(path)
            outcome=validate_saved(record,wallet,row,states[wallet]['tip_digest'],master['digest'])
            (saved if outcome=='matched' else blocked)[wallet]=record
        else:remaining.append((wallet,row))
    if persist and folder.exists():
        known={evidence_path(folder,w) for w,_ in queue}
        require(set(folder.glob('*.json'))<=known,'orphan activation checkpoint')
    pending_path = folder.parent / 'pending.json'
    pending = {}
    if persist and pending_path.exists():
        old = checked(read(pending_path))
        require(old['version'] == 1 and old['master_digest'] == master['digest'] and old['anchor'] == ANCHOR,
                'deployment retry checkpoint differs from anchor')
        pending = {w: old['failures'][w] for w, row in remaining
                   if w in old['failures'] and old['failures'][w]['tx'] == row['tx']}
    ready = deployment_queue(remaining, pending, int(time.time())) if persist else remaining
    before_saved=len(saved);before_blocked=len(blocked)
    deadline=time.monotonic()+seconds
    if center is request:center=partial(center,deadline=deadline)
    if alternate is tonapi_request:alternate=partial(alternate,deadline=deadline)
    records=[];failures=[];attempted=0;stop=None
    work = ready[:limit]
    batch, batch_error = {}, None
    if persist and work:
        try:
            batch = transactions_by_hash(center, [row['tx'] for _, row in work])
        except (OSError, ValueError, KeyError, TypeError) as ex:
            batch_error = type(ex).__name__ + ': ' + str(ex)[:160]
    for w,row in work:
        if time.monotonic()>=deadline:stop='budget';break
        attempted+=1;attempts=[]
        try:raw,initial=capture_queued(w,row,batch,center,alternate,attempts)
        except OSError as e:
            if isinstance(e,TimeoutError) and (str(e) == BUDGET_EXHAUSTED or time.monotonic() >= deadline):
                stop='budget'
                break
            pending[w] = {'at':int(time.time()),'tx':row['tx'],'reason':str(e)[:160]}
            failures.append({'wallet':w,'tx':row['tx'],'reason':str(e),'attempts':attempts})
            if getattr(e, 'code', None) == 404:
                continue
            stop=type(e).__name__
            break
        except (ValueError,KeyError,TypeError,AttributeError,IndexError) as e:
            failures.append({'wallet':w,'tx':row['tx'],'reason':str(e),'attempts':attempts})
            if persist and str(e)==BLOCKED_CODE and attempts and attempts[-1].get('error')==BLOCKED_CODE:
                blocked[w]=persist_observation(folder,w,row,states[w]['tip_digest'],master['digest'],
                    attempts[-1]['raw'],None,attempts,'blocked_historical_code')
                pending.pop(w, None)
            else:
                pending[w] = {'at':int(time.time()),'tx':row['tx'],'reason':str(e)[:160]}
            continue
        if persist:
            saved[w]=persist_observation(folder,w,row,states[w]['tip_digest'],master['digest'],
                raw,initial,attempts,'matched')
        pending.pop(w, None)
        records.append({'wallet':w,'activation':row,'chain_tip_digest':states[w]['tip_digest'],
                        'initial':initial,'code_observation':code_observation(states[w],initial),'raw':raw,'capture_method':attempts[-1]['method'],'attempts':attempts})
    summary={'anchor':ANCHOR,'master_digest':master['digest'],'root_wallets':len(roots),'linked_accounts':len(linked),
             'candidate_accounts':len(candidates),'nonroot_linked_wallets':len(linked-roots),
             'root_wallets_with_scanned_code':len(root_checks),
             'root_wallets_with_different_code':sum(x['different_code_rows']>0 for x in root_checks),
             'root_wallets_with_missing_code':sum(x['missing_code_rows']>0 for x in root_checks),
             'activation_candidates':len(queue),'unavailable_activations':len(unavailable),
             'unavailable_reasons':dict(Counter(x['reason'] for x in unavailable)),
             'attempted':attempted,'matching_initial_state':len(records),'failed':len(failures),
             'unattempted_candidates':len(remaining)-attempted,
             'persistent_mode':persist,'persisted_matches':len(saved),'persisted_blocked_historical_code':len(blocked),
             'replayed_matches':before_saved,'replayed_blocked_historical_code':before_blocked,
             'persistent_unresolved_candidates':len(queue)-len(saved)-len(blocked) if persist else None,'failure_reasons':dict(Counter(x['reason'] for x in failures)),
             'verified_with_different_code':sum(x['code_observation']['different_code_rows']>0 for x in records),
             'verified_with_missing_code':sum(x['code_observation']['missing_code_rows']>0 for x in records),
             'capture_methods':dict(Counter(x['capture_method'] for x in records)),
             'first_attempt_errors':dict(Counter(x['attempts'][0]['error'] for x in records+failures if x['attempts'] and 'error' in x['attempts'][0])),
             'batch_returned':len(batch),'batch_error':batch_error,
             'retry_deferred_candidates':len(remaining)-len(ready),'pending_activation_failures':len(pending),'stop_reason':stop,'scope':'Bounded linked non-mint initial activation and historical code observations; not owner persistence, block proof, balance or trade classification'}
    publish(signed({**summary,'records':records,'failures':failures,'unavailable':unavailable,'root_code_checks':root_checks}),out)
    if persist:
        publish(signed({'version':1,'anchor':ANCHOR,'master_digest':master['digest'],'failures':pending}),
                pending_path)
        publish(signed({**summary,'observation_digests':{w:x['digest'] for w,x in sorted({**saved,**blocked}.items())}}),
                g/'wallet-deployment'/'status.json')
    print('LINKED DEPLOYMENT DIAGNOSTIC',json.dumps(summary,sort_keys=True),flush=True)
    return summary

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--store',type=Path,required=True);p.add_argument('--out',type=Path,required=True);p.add_argument('--limit',type=int,default=30);p.add_argument('--seconds',type=int,default=115);p.add_argument('--persist',action='store_true');a=p.parse_args();run(a.store,a.out,limit=a.limit,seconds=a.seconds,persist=a.persist)
