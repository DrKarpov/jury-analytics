"""Economic migration bridge: bind existing claims to exact paired deliveries.

Provider labels and legacy overlays are hypotheses, not protocol settlement
proof. Even independent endpoint swap agreement does not prove native quote,
fees, LP semantics or historical owner continuity. No public trade totals.
"""
from collections import Counter,defaultdict
from continuation_shadow import require
from genesis_checkpoint import ANCHOR
from indexer import digest,hash_id,integer
from provider import address
from wallet_history import successful

RULE='economic_claim_binding_v1'

def bind(projection,observed,transfers,events,revision_by_trace,audits,cutoff):
    indexed={};claims=defaultdict(list);claim_ids=set()
    for raw in transfers:
        require(integer(raw['time'])<=cutoff,'indexed row beyond economic target')
        tx=hash_id(raw['tx'])
        require(tx not in indexed,'duplicate indexed transaction identity')
        indexed[tx]=raw
    for claim in events:
        cid=claim['id'];require(cid not in claim_ids,'duplicate economic claim id');claim_ids.add(cid)
        tx=hash_id(claim['transfer_tx'])
        require(tx in indexed and indexed[tx]['trace']==claim['trace'],'orphan economic claim')
        claims[tx].append(claim)
    deliveries={};endpoint_usage=defaultdict(list)
    for e in projection['events']:
        mid=e['id'];require(mid not in deliveries,'duplicate delivery identity')
        deliveries[mid]=e
        for tx in {e['sender_tx'],e['recipient_tx']}:
            if tx in indexed:endpoint_usage[tx].append(mid)
    records=[];consumed=set();bound_claims=set();audit_counts=Counter()
    for mid,e in sorted(deliveries.items()):
        rec={'movement_id':mid,'sender_tx':e['sender_tx'],'recipient_tx':e['recipient_tx'],
             'amount_raw':e['amount_raw'],'recipient_time':e['recipient_time'],
             'status':'no_indexed_endpoint','claim':None}
        require(integer(e['recipient_time'])<=cutoff,'delivery beyond economic target')
        sender=observed[e['sender_tx']][1];recipient=observed[e['recipient_tx']][1]
        require(observed[e['sender_tx']][0]==e['source_wallet'] and observed[e['recipient_tx']][0]==e['destination_wallet']
                and successful(sender) and successful(recipient),'delivery endpoints differ from observations')
        endpoints=[(tx,row,indexed[tx]) for tx,row in ((e['sender_tx'],sender),(e['recipient_tx'],recipient)) if tx in indexed]
        if len(endpoints)>1 or any(len(endpoint_usage[tx])!=1 for tx,_,_ in endpoints):
            rec['status']='ambiguous_indexed_endpoint'
        elif endpoints:
            tx,row,idx=endpoints[0]
            rec['index_tx']=tx;rec['trace']=idx['trace']
            if (idx['aborted'] is not False or integer(idx['lt'])!=row['lt'] or integer(idx['time'])!=row['time']
                    or integer(idx['amount_raw'])!=integer(e['amount_raw'])):
                rec['status']='indexed_endpoint_conflict'
            else:
                consumed.add(tx)
                rec['status']='delivery_bound_no_economic_claim'
                request=sender.get('in')
                rec['source_owner_request_agrees']=bool(request and request['token_opcode']=='0x0f8a7ea5'
                    and request['bounced'] is False and request['source']==address(idx['source'])
                    and request['destination']==e['source_wallet'] and request['amount_raw']==e['amount_raw'])
                cs=claims[tx]
                if len(cs)>1:rec['status']='ambiguous_economic_claim'
                elif cs:
                    c=cs[0];kind=c['kind']
                    owner_ok=(kind=='buy' and c['wallet']==idx['destination'] or
                              kind=='sell' and c['wallet']==idx['source'] or
                              kind=='transfer' and c['wallet']==idx['source'] and c.get('destination')==idx['destination'])
                    if not owner_ok or integer(c['amount_raw'])!=integer(e['amount_raw']) or not 0<integer(c['time'])<=cutoff:
                        rec['status']='economic_claim_conflict'
                    else:
                        require(c['id'] not in bound_claims,'economic claim reused')
                        bound_claims.add(c['id'])
                        rec['claim']={k:c[k] for k in ('id','kind','wallet','time','amount_raw')}
                        rec['claim']['digest']=digest(c)
                        if kind=='transfer':
                            rec['status']='bound_transfer_claim'
                        else:
                            rev=revision_by_trace.get(c['trace'])
                            audit=audits.get((c['trace'],rev),{})
                            ast=audit.get('status','pending');audit_counts[ast]+=1
                            rec['trace_revision']=rev
                            rec['endpoint_swap_audit']=ast
                            rec['claim'].update(venue=c.get('venue'),quote_asset=c.get('quote_asset'),
                                                quote_raw=c.get('quote_raw'),quote_status=c.get('quote_status'))
                            quote=c.get('quote_raw')
                            if c.get('quote_status')=='unresolved' or c.get('quote_asset') in (None,'UNKNOWN') or quote is None or integer(quote)==0:
                                rec['status']='bound_swap_claim_quote_unresolved'
                            elif ast=='match':rec['status']='bound_swap_claim_endpoint_audit_match'
                            else:rec['status']='bound_swap_claim_endpoint_audit_not_matched'
        records.append(rec)
    remaining=sorted(set(indexed)-consumed)
    orphan_claims=sorted(claim_ids-bound_claims)
    counts=Counter(x['status'] for x in records)
    require(sum(counts.values())==len(deliveries),'economic movement census mismatch')
    return {'rule':RULE,'cutoff':cutoff,'movement_count':len(records),'indexed_count':len(indexed),
            'indexed_endpoints_bound':len(consumed),'indexed_endpoints_not_bound':len(remaining),
            'economic_claim_count':len(claim_ids),'economic_claims_bound':len(bound_claims),
            'economic_claims_not_bound':len(orphan_claims),'movement_status_counts':dict(counts),
            'historical_status_counts':dict(Counter(x['status'] for x in records if x['recipient_time']<=ANCHOR)),
            'post_anchor_status_counts':dict(Counter(x['status'] for x in records if x['recipient_time']>ANCHOR)),
            'bound_claim_kind_counts':dict(Counter(x['claim']['kind'] for x in records if x['claim'])),
            'bound_claim_venue_counts':dict(Counter(x['claim'].get('venue') or 'unknown' for x in records if x['claim'] and x['claim']['kind'] in ('buy','sell'))),
            'bound_swap_endpoint_audit_counts':dict(audit_counts),
            'bound_source_owner_request_agrees':sum(x.get('source_owner_request_agrees',False) for x in records),
            'records':records,'unbound_indexed_transactions':remaining,'unbound_claim_ids':orphan_claims,
            'scope':'delivery-backed legacy economic claims only; not verified economic classification, LP, quote settlement, fees, owner continuity or PnL'}

def run(store,projection,observed,cutoff,*,raw_limit=6):
    from persistent_preview import corrected_history
    from current_audit import revisions,replay,summarize,primary_swaps
    h,_,_,_=corrected_history(store)
    require(h.cutoff==cutoff,'economic history cutoff differs from journal')
    current=revisions(h);audits,_,_=replay(store,h)
    summarize(current,audits,primary_swaps(h))
    rows=list(h.transfers.values());events=[e for es in h.events.values() for e in es]
    result=bind(projection,observed,rows,events,current,audits,cutoff)
    reversed_projection={**projection,'events':list(reversed(projection['events']))}
    require(result==bind(reversed_projection,observed,reversed(rows),reversed(events),current,audits,cutoff),
            'economic claim binding replay order differs')
    from economic_raw import run as raw_direct_transfer
    raw_direct=raw_direct_transfer(store,result['records'],h,observed,limit=raw_limit)
    raw_routes=raw_direct.pop('route_inputs')
    result_digest=digest(result)
    compact={k:v for k,v in result.items() if k not in ('records','unbound_indexed_transactions','unbound_claim_ids')}
    # Full deterministic mapping can be regenerated; avoid a large mutable
    # derived file in the Git evidence store. Persist exact scope and digests.
    return {**compact,'history_head':h.head,'projection_digest':digest(projection),
            'raw_direct_transfer':raw_direct,'raw_route_inputs':raw_routes,'result_digest':result_digest,'movement_mapping_digest':digest(result['records']),
            'unbound_index_digest':digest(result['unbound_indexed_transactions']),
            'unbound_claim_digest':digest(result['unbound_claim_ids']),
            'reverse_replay_equal':True,
            'unbound_movement_examples':[x for x in result['records'] if not x['claim']][:10]}
