"""First raw economic adapter: conservative direct-transfer trace shape.

A recognized trace contains one exact JURY delivery, one owner-initiated
request, and only matching notification/excess edges. It is not a historical
owner-state proof. Unknown or compound traces are not assigned trade labels.
"""
import time
from collections import Counter
from functools import partial
from continuation_shadow import require
from genesis_checkpoint import ANCHOR,checked,signed
from indexer import digest,integer,publish
from liquidity_proof import Graph,account,good,op,peer,body,lt
from provider import address,tonapi_request
from recovery import read
from wallet_history import row,INTERNAL

RULE='direct_transfer_shape_v1'
TRANSFER='0x0f8a7ea5'
NOTIFY='0x7362d09c'
EXCESS='0xd53276db'

def normalized_agrees(raw,wallet,saved):
    normalized=row(raw,wallet,True)
    return all(saved.get(k)==v for k,v in normalized.items()) and raw.get('success')==saved['alternate_success']

def verify(tree,trace,indexed,movement,observed):
    require(indexed['tx']==movement['sender_tx'],'unsupported indexed endpoint')
    g=Graph(tree,trace);s=movement['sender_tx'];v=movement['recipient_tx']
    root,recipient,qid=g.bind(indexed)
    require(root==trace and recipient==v,'transfer is not a single root-initiated delivery')
    source=address(indexed['source']);destination=address(indexed['destination'])
    require(source!=destination and account(g.txs[root])==source and good(g.txs[root]),'unsupported root owner')
    external=g.txs[root].get('in_msg') or {}
    require(external.get('msg_type')=='ext_in_msg','root is not an external owner request')
    sw,saved_s=observed[s];dw,saved_v=observed[v]
    require(normalized_agrees(g.txs[s],sw,saved_s) and normalized_agrees(g.txs[v],dw,saved_v),
            'raw trace endpoints disagree with independent delivery')
    require(saved_v['in']['hash']==movement['movement_id'],'canonical delivery hash mismatch')
    require(len({source,destination,sw,dw})==4,'overlapping wallet roles')
    expected={(root,s),(s,v)}
    notices=excesses=0
    for h,x in g.txs.items():
        require(good(x),'failed transaction in direct transfer')
        declared={m['hash'] for m in x.get('out_msgs',[]) if m.get('msg_type')=='int_msg'}
        actual={m['hash'] for _,m in g.children[h]}
        require(declared==actual,'incomplete direct transfer graph')
        for y,m in g.children[h]:
            require(m.get('bounced') is False,'bounced direct transfer edge')
            if (h,y) in expected:continue
            if h==v and op(m)==NOTIFY and account(g.txs[y])==destination:
                d=body(m)
                require(integer(d['query_id'])==qid and integer(d['amount'])==integer(indexed['amount_raw'])
                        and address(d['sender'])==source,'transfer notification mismatch')
                notices+=1
            elif h==v and op(m)==EXCESS and account(g.txs[y])==source:
                require(integer(body(m)['query_id'])==qid,'excess query mismatch')
                excesses+=1
            else:raise ValueError('additional or unsupported causal leg')
            require(not g.children[y],'recipient callback has further effects')
    require(notices<=1 and excesses<=1,'duplicate auxiliary transfer legs')
    require(len(g.txs)==3+notices+excesses,'unexpected direct transfer graph size')
    return {'rule':RULE,'kind':'direct_transfer_shape_supported','trace':trace,
            'movement_id':movement['movement_id'],'sender_tx':s,'recipient_tx':v,
            'source_owner_request':source,'destination_owner_request':destination,
            'amount_raw':indexed['amount_raw'],'query_id':str(qid),
            'notification_count':notices,'excess_count':excesses,
            'scope':'raw causal direct-transfer shape and exact compared JURY delivery; not historical owner continuity or quote proof'}

def candidates(records,history):
    result={}
    for m in records:
        if m['status'] not in ('bound_transfer_claim','delivery_bound_no_economic_claim'):continue
        t=m['trace'];rows=history.traces[t]
        if len(rows)!=1 or m['index_tx']!=m['sender_tx']:continue
        if any(c['kind']!='transfer' for c in history.events.get(t,[])):continue
        result[t]=(m,rows[0])
    return result

def run(store,records,history,observed,fetch=tonapi_request,limit=6,seconds=22):
    require(1<=limit<=20 and 0<seconds<=60,'invalid raw adapter budget')
    folder=store/'continuation'/'v1'/'economic-raw';folder.mkdir(parents=True,exist_ok=True)
    dest=folder/'observations';dest.mkdir(exist_ok=True)
    wanted=candidates(records,history)
    fps={t:digest({'rule':RULE,'movement_id':m['movement_id'],'indexed':idx}) for t,(m,idx) in wanted.items()}
    active={};stale=0
    for path in sorted(dest.glob('*.json')):
        rec=checked(read(path));t=rec['trace']
        require(path.stem==t+'-'+rec['fingerprint'],'raw economic filename mismatch')
        if fps.get(t)!=rec['fingerprint']:stale+=1;continue
        require(t not in active,'duplicate active raw observation')
        m,idx=wanted[t]
        outcome=evaluate(rec['raw'],t,idx,m,observed)
        require(outcome==rec['outcome'],'raw economic replay mismatch')
        active[t]=rec
    pending=folder/'pending.json'
    old=checked(read(pending)) if pending.exists() else {'rule':RULE,'failures':{}}
    require(old['rule']==RULE,'raw economic pending rule mismatch')
    failures={t:x for t,x in old['failures'].items() if fps.get(t)==x['fingerprint'] and t not in active}
    now=int(time.time());deadline=time.monotonic()+seconds
    if fetch is tonapi_request:fetch=partial(fetch,deadline=deadline)
    todo=[t for t in wanted if t not in active and now-failures.get(t,{}).get('at',0)>=600]
    # Interleave legacy transfer claims with previously unclassified candidates.
    old_claim=sorted((t for t in todo if wanted[t][0]['claim']),key=lambda t:(wanted[t][1]['time'],t))
    unknown=sorted((t for t in todo if not wanted[t][0]['claim']),key=lambda t:(wanted[t][1]['time'],t))
    queue=[]
    while old_claim or unknown:
        for group in (old_claim,unknown):
            if group:queue.append(group.pop(0))
    attempts=added=0;stop=None
    for t in queue[:limit]:
        if time.monotonic()>=deadline:stop='budget';break
        attempts+=1;m,idx=wanted[t]
        try:raw=fetch('traces/'+t,{})
        except (OSError,ValueError,KeyError,TypeError) as ex:
            failures[t]={'fingerprint':fps[t],'at':int(time.time()),'reason':type(ex).__name__+': '+str(ex)[:160]}
            if isinstance(ex,OSError) and getattr(ex,'code',None)!=404:stop=type(ex).__name__;break
            continue
        outcome=evaluate(raw,t,idx,m,observed)
        # Incomplete, provider-changing or undecodable responses remain retryable.
        if outcome['status']=='unresolved':
            failures[t]={'fingerprint':fps[t],'at':int(time.time()),'reason':outcome['reason']}
            continue
        rec=signed({'version':1,'rule':RULE,'trace':t,'fingerprint':fps[t],'raw':raw,'outcome':outcome})
        path=dest/(t+'-'+fps[t]+'.json');require(not path.exists(),'raw economic observation exists')
        publish(rec,path);active[t]=rec;failures.pop(t,None);added+=1
    for t,rec in active.items():
        m,idx=wanted[t];require(evaluate(rec['raw'],t,idx,m,observed)==rec['outcome'],'raw adapter cold replay differs')
    publish(signed({'rule':RULE,'failures':failures}),pending)
    supported=[x['outcome']['proof'] for x in active.values() if x['outcome']['status']=='supported']
    supported.sort(key=lambda x:x['movement_id'])
    require(len({x['movement_id'] for x in supported})==len(supported),'duplicate raw adapter movement')
    return {'rule':RULE,'candidate_traces':len(wanted),'legacy_transfer_candidates':sum(bool(m['claim']) for m,_ in wanted.values()),
            'unclassified_candidates':sum(not m['claim'] for m,_ in wanted.values()),
            'raw_supported_direct_transfer_shapes':len(supported),
            'previously_unclassified_supported':sum(not wanted[x['trace']][0]['claim'] for x in supported),
            'new_observations':added,'attempted':attempts,'stale_observations':stale,
            'pending_failures':len(failures),'pending_or_unverified':len(wanted)-len(active),
            'failure_reasons':dict(Counter(x['reason'] for x in failures.values())),
            'proof_digest':digest(supported),'examples':supported[:6],'stop_reason':stop,'cold_replay_equal':True,
            'scope':'bounded raw direct-transfer adapter; not final owner proof, trade classification, liquidity or PnL'}

def evaluate(raw,t,idx,m,observed):
    try:return {'status':'supported','proof':verify(raw,t,idx,m,observed)}
    except (ValueError,KeyError,TypeError,AttributeError,IndexError) as ex:
        return {'status':'unresolved','reason':type(ex).__name__+': '+str(ex)[:160]}
