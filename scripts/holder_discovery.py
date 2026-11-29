"""Independent holder-census discovery through replayable peer prefixes.

Holder observations nominate addresses, not roots or accounting facts.
Full prefix identity plus exact graph linkage is still required for posting.
"""
import time
from collections import Counter
from functools import partial
from continuation_shadow import require
from genesis_checkpoint import ANCHOR,checked,signed
from holder_state import validate as validate_holder
from indexer import integer,publish
from peer_prefix import start,apply,capture,identity
from provider import request,tonapi_request
from recovery import read
from wallet_history import compare,key,successful,valid_internal

def candidate_proof(record,md):
    checked(record)
    require(record['version']==1 and record['master_digest']==md,'holder candidate identity mismatch')
    holder=validate_holder(record['holder'])
    h=holder['observation'];wallet=record['wallet'];target=integer(record['target'])
    matches=[x for x in h['wallets'] if x['wallet']==wallet]
    require(len(matches)==1,'holder candidate absent from census')
    require(record['holder_wallet']==matches[0] and 0<h['started_at']<=h['observed_at'] and target>ANCHOR,
            'holder candidate scope mismatch')
    c=record['raw']['center']['transactions'];a=record['raw']['alternate']['transactions']
    require(len(c)==len(a)==1,'holder candidate tip not unique')
    row=compare(c[0],a[0],wallet)
    require(ANCHOR<row['time']<=target and row==record['tip'],'holder candidate tip mismatch or before anchor')
    return {'digest':record['digest'],'edge':{'peer':wallet},'counterpart':row,'target':target}

def load_candidates(folder,md):
    result={}
    for path in sorted((folder/'holder-candidates').glob('*.json')):
        record=read(path);proof=candidate_proof(record,md);wallet=record['wallet']
        require(path.stem==key(wallet),'holder candidate filename mismatch')
        result[wallet]=proof
    return result

def load_prefixes(folder,proofs,md):
    result={}
    root=folder/'holder-prefixes'
    if not root.exists():return result
    for d in sorted(root.iterdir()):
        require(d.is_dir(),'invalid holder prefix path')
        wallet=d.name.replace('_',':',1)
        require(wallet in proofs and key(wallet)==d.name,'holder prefix without candidate')
        proof=proofs[wallet];state=start(proof)
        paths=sorted(d.glob('page-*.json'));require(bool(paths),'empty holder prefix')
        for i,path in enumerate(paths):
            require(path.name==f'page-{i:08d}.json','holder prefix sequence gap')
            state=apply(state,read(path),proof,md)
        result[wallet]=state
    return result

def run(store,folder,md,target,known,center=request,alternate=tonapi_request,limit=3,seconds=20):
    require(0<=limit<=10 and 0<seconds<=60,'invalid holder discovery budget')
    proofs=load_candidates(folder,md);prefixes=load_prefixes(folder,proofs,md)
    initial=len(proofs);initial_pages=sum(s['pages'] for s in prefixes.values())
    latest=store/'holders'/'latest.json';status=store/'holders'/'status.json'
    holder=None;new={};owner_conflicts={}
    if latest.exists() and status.exists():
        holder=validate_holder(read(latest));hstatus=read(status)
        require(hstatus.get('last_valid_digest')==holder['digest'],'holder discovery status mismatch')
        if hstatus.get('status')=='observations_match':
            new={x['wallet']:x for x in holder['observation'].get('wallets',[]) if x['wallet'] not in known}
    pending=folder/'holder-discovery-pending.json'
    old=checked(read(pending)) if pending.exists() else {'master_digest':md,'failures':{}}
    require(old['master_digest']==md,'holder discovery pending identity mismatch')
    failures={k:v for k,v in old['failures'].items() if k in proofs or k in new}
    now=int(time.time());deadline=time.monotonic()+seconds
    if center is request:center=partial(center,deadline=deadline)
    if alternate is tonapi_request:alternate=partial(alternate,deadline=deadline)
    todo=sorted((set(proofs)|set(new))-{w for w,s in prefixes.items() if s['complete']},
                key=lambda w:(w not in proofs,failures.get(w,{}).get('at',0),w))
    attempted=0;stop=None
    for wallet in todo:
        if attempted>=limit:break
        if time.monotonic()>=deadline:stop='budget';break
        if now-failures.get(wallet,{}).get('at',0)<600:continue
        attempted+=1
        try:
            if wallet not in proofs:
                c=center('transactions',{'account':wallet,'sort':'desc','limit':1,'end_utime':target})
                require(len(c['transactions'])==1,'no unique holder candidate tip')
                lt=integer(c['transactions'][0]['lt'])
                a=alternate(f'blockchain/accounts/{wallet}/transactions',{'sort_order':'desc','limit':1,'before_lt':lt+1})
                require(len(a['transactions'])==1,'alternate holder candidate tip unavailable')
                row=compare(c['transactions'][0],a['transactions'][0],wallet)
                rec=signed({'version':1,'master_digest':md,'wallet':wallet,'target':target,
                            'holder':holder,'holder_wallet':new[wallet],'tip':row,'raw':{'center':c,'alternate':a}})
                proof=candidate_proof(rec,md)
                path=folder/'holder-candidates'/(key(wallet)+'.json')
                require(not path.exists(),'holder candidate already persisted')
                path.parent.mkdir(parents=True,exist_ok=True);publish(rec,path);proofs[wallet]=proof
            proof=proofs[wallet];state=prefixes.get(wallet) or start(proof)
            rec,advanced=capture(state,proof,md,center,alternate)
            path=folder/'holder-prefixes'/key(wallet)/f"page-{state['pages']:08d}.json"
            require(not path.exists(),'holder prefix page already persisted')
            path.parent.mkdir(parents=True,exist_ok=True);publish(rec,path);prefixes[wallet]=advanced
            failures.pop(wallet,None)
        except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError) as e:
            failures[wallet]={'at':int(time.time()),'reason':type(e).__name__+': '+str(e)[:180]}
            if isinstance(e,OSError) and getattr(e,'code',None)!=404:stop=type(e).__name__;break
    require(load_candidates(folder,md)==proofs,'holder candidates cold replay differs')
    restored=load_prefixes(folder,proofs,md)
    require(restored==prefixes,'holder prefix cold replay differs')
    bases={};reasons=Counter()
    for wallet,state in restored.items():
        ident,why=identity(state)
        if ident is None:reasons[why]+=1;continue
        rec=read(folder/'holder-candidates'/(key(wallet)+'.json'))
        if ident['owner_candidate']!=rec['holder_wallet']['owner']:
            owner_conflicts[wallet]='initial owner differs from observed holder owner';continue
        bases[wallet]=state
    publish(signed({'master_digest':md,'failures':failures}),pending)
    summary={'version':1,'master_digest':md,'target_timestamp':target,'unknown_positive_holders':len(new),
             'candidate_records':len(proofs),'new_candidate_records':len(proofs)-initial,
             'prefixes_started':len(restored),'complete_prefixes':sum(s['complete'] for s in restored.values()),
             'new_prefix_pages':sum(s['pages'] for s in restored.values())-initial_pages,
             'identity_supported_prefixes':len(bases),'identity_unresolved_reasons':dict(reasons),
             'owner_conflicts':owner_conflicts,'pending_failures':len(failures),
             'failure_reasons':dict(Counter(v['reason'] for v in failures.values())),
             'attempted':attempted,'stop_reason':stop,'cold_replay_equal':True,
             'scope':'holder-nominated complete prefixes with initial identity; exact graph linkage still required, no owner continuity or balance proof'}
    return bases,summary

def inbound_sender_focus(bases,holder_cursors,states,regular,eligible,target):
    """Use independently verified receipts to nominate missing senders.

    No new root or movement is created. A sender already observed through
    receipt time without the matching send needs investigation, not polling
    on the same stale hint.
    """
    focus=Counter();counts=Counter();seen=set()
    for w,s in sorted(bases.items()):
        rows=s['rows']+holder_cursors.get(w,{}).get('new_rows',[])
        for row in rows:
            m=row['in']
            if not ANCHOR<row['time']<=target or not successful(row) or not valid_internal(m,w,'destination'):
                continue
            mid=m['hash']
            require(mid not in seen,'duplicate holder inbound message hint')
            seen.add(mid);peer=m['source']
            if peer not in eligible:
                counts['sender_outside_regular_eligible']+=1;continue
            source_rows=states[peer]['rows']+regular.get(peer,{}).get('new_rows',[])
            if any(successful(x) and x['lt']<row['lt'] and m in x['out'] for x in source_rows):
                counts['sender_message_already_observed']+=1;continue
            c=regular.get(peer)
            if c and c['tip_reached'] and c['target']>=row['time']:
                counts['sender_covered_without_matching_message']+=1;continue
            focus[peer]+=1;counts['sender_requires_catchup']+=1
    return focus,dict(counts)

def sender_hints(folder,md,states,regular,eligible,target):
    # Revalidate the original holder census, raw tip, immutable predecessor
    # pages, initial identity and every continuation envelope before using
    # a receipt as a scheduling hint. No status-only trust.
    from continuation_store import load
    proofs=load_candidates(folder,md)
    prefixes=load_prefixes(folder,proofs,md)
    bases={}
    for w,s in prefixes.items():
        ident,_=identity(s)
        if ident is None:continue
        rec=read(folder/'holder-candidates'/(key(w)+'.json'))
        if ident['owner_candidate']==rec['holder_wallet']['owner']:bases[w]=s
    live={w:s for w,s in bases.items() if s['tip']['time']>ANCHOR}
    cursors=load(folder/'holder-accounts',live,set(live),md)
    require(all(c['target']<=target for c in cursors.values()),'holder sender hint target rollback')
    return inbound_sender_focus(bases,cursors,states,regular,eligible,target)
