"""Unified shadow projection of replayed discovery sources and peer cursors.

Only complete, identity-supported peer prefixes enter this projection.
Counterparts can extend an existing exact prefix. Other isolated rows remain discovery evidence.
"""
import argparse,json,time
from collections import Counter
from functools import partial
from itertools import zip_longest
from pathlib import Path
from canonical_movements import Observations
from economic_bridge import run as economic_bridge
from holder_discovery import run as holder_discovery
from balance_diagnostic import run as balance_diagnostic
from execution_evidence import capture as capture_execution
from delivery_journal import build as build_journal,compact as compact_journal,preserve as preserve_journal,repair_plan
from continuation_shadow import capture,require
from continuation_store import cursor,apply,load,next_target
from counterpart_discovery import validate,record_key
from peer_prefix import load_prefixes,identity
from peer_activation import load as load_activations
from master_continuation import load as load_master,messages_from,receipt_proof
from master_wallet_prefix import acquire as acquire_master_wallets
from genesis_checkpoint import ANCHOR,checked,signed,validate_master,validate_receipt
from indexer import digest,integer,publish
from provider import request,tonapi_request
from recovery import read
from signed_block_counterparts import bridges as signed_predecessor_bridges, pending_pages, replay as replay_signed_blocks
from wallet_history import graph,key,load_wallets,previous_repair_plan,successful,valid_internal

def add_peers(obs,bases,cursors):
    included=[];conflicts={}
    for w,s in sorted(bases.items()):
        rows=s['rows']+cursors.get(w,{}).get('new_rows',[])
        if any(x['tx'] in obs.rows and obs.rows[x['tx']]!=(w,x) for x in rows):
            conflicts[w]='normalized observation conflict';continue
        obs.ingest((w,x) for x in rows)
        included.append(w)
    return included,conflicts


def extend_counterparts(obs,wallets,proofs,target):
    """Append independently compared rows only at an existing account-chain tip."""
    heads={}
    for wallet,row in obs.rows.values():
        if wallet in wallets and (wallet not in heads or row['lt']>heads[wallet]['lt']):
            heads[wallet]=row
    candidates={}
    conflicts={}
    for proof in sorted(proofs,key=lambda value:value['digest']):
        wallet=proof['edge']['peer']
        row=proof['counterpart']
        tx=row['tx']
        if wallet not in heads or tx in obs.rows or not ANCHOR<row['time']<=target:
            continue
        if tx in candidates:
            other_wallet,other_row,_=candidates[tx]
            if wallet!=other_wallet or row!=other_row:
                conflicts[wallet]=conflicts[other_wallet]='conflicting compared transaction'
            continue
        candidates[tx]=(wallet,row,proof['digest'])
    successors={}
    for wallet,row,evidence in candidates.values():
        previous=(wallet,row['previous_lt'],row['previous_tx'],row['state_before'])
        successors.setdefault(previous,[]).append((row,evidence))
    appended=[]
    for wallet,head in sorted(heads.items()):
        while wallet not in conflicts:
            following=successors.get((wallet,head['lt'],head['tx'],head['state_after']),[])
            if not following:
                break
            if len(following)!=1:
                conflicts[wallet]='competing transactions at an observed prefix tip'
                break
            row,evidence=following[0]
            if row['lt']<=head['lt'] or row['time']<head['time']:
                conflicts[wallet]='counterpart does not advance its prefix'
                break
            obs.ingest(((wallet,row),))
            appended.append({'wallet':wallet,'tx':row['tx'],'counterpart_digest':evidence})
            head=row
    return {'appended_rows':len(appended),'wallets_extended':len({row['wallet'] for row in appended}),
            'appended_digest':digest(appended),'conflicts':conflicts}


def assert_preserved(before,after):
    old={x['id']:x for x in before['events']};new={x['id']:x for x in after['events']}
    require(all(new.get(k)==v for k,v in old.items()),'unified projection changed existing movement')

def frontier(obs,roots):
    states={}
    for w,row in obs.rows.values():states.setdefault(w,{'rows':[]})['rows'].append(row)
    linked,_,_,matched=graph(states,roots)
    edges=[]
    for w in sorted(linked):
        for r in states.get(w,{}).get('rows',[]):
            if r['time']<=ANCHOR or not successful(r):continue
            for side,msgs,direction,peer in (('outgoing',r['out'],'source','destination'),
                                             ('incoming',[r['in']],'destination','source')):
                for m in msgs:
                    if valid_internal(m,w,direction) and m['hash'] not in matched:
                        edges.append({'side':side,'message':m['hash'],'wallet':w,'peer':m[peer],
                                      'transaction':r['tx'],'lt':str(r['lt']),'time':r['time'],'amount_raw':m['amount_raw']})
    edges.sort(key=lambda e:(e['side'],e['message']))
    require(len({(e['side'],e['message']) for e in edges})==len(edges),'duplicate unified frontier edge')
    return edges

def cursor_work(peer, holder, master=()):
    """Interleave ordered sources, starting with the higher-priority head."""
    sources = [('peer', peer), ('holder', holder), ('master', master)]
    sources.sort(key=lambda source: (not source[1], source[1][0][1] if source[1] else ()))
    for batch in zip_longest(*(items for _, items in sources)):
        for (name, _), item in zip(sources, batch):
            if item is not None:
                yield name, item[0]


def verified_cursors(*sources):
    """Choose coverage only from prefixes accepted into the projection."""
    result = {}
    def rank(current):
        return current['tip_reached'], current['target'], current['last_observed_at']
    for included, cursors in sources:
        for wallet in included:
            candidate = cursors.get(wallet)
            if candidate is not None and (wallet not in result or rank(candidate) > rank(result[wallet])):
                result[wallet] = candidate
    return result


def run(store,center=request,alternate=tonapi_request,limit=6,seconds=40,*,raw_limit=6,replay_only=False,signed_blocks=None):
    require(1<=limit<=20 and 1<=seconds<=120,'invalid unified peer budget')
    if replay_only:
        limit = raw_limit = 0
    g=store/'genesis'/'v1';master=read(g/'master.json');md=master['digest'];messages=validate_master(master)
    roots=set();historical_receipts={}
    historical_emissions={k:v for k,v in messages.items() if not v['master_aborted']}
    for path in sorted((g/'receipts').glob('*.json')):
        q=validate_receipt(read(path),messages[path.stem],md)
        if integer(q['recipient_at'])<=ANCHOR:
            roots.add(q['wallet']);historical_receipts[path.stem]=q
    states=load_wallets(g/'wallet-history',md)
    linked,_,_,_=graph(states,roots)
    eligible={w for w in linked if states.get(w,{}).get('complete') and states[w]['rows']}
    folder=store/'continuation'/'v1'
    target=integer(read(store/'update-status.json')['cutoff'])
    legacy_status=checked(read(folder/'status.json'))
    require(legacy_status['master_digest']==md and legacy_status['target_timestamp']==target,'legacy continuation stale')
    cursors=load(folder/'accounts',states,eligible,md)
    obs=Observations()
    obs.ingest((w,x) for w,s in states.items() for x in s['rows'])
    historical_journal=build_journal(obs,roots,historical_emissions,historical_receipts,ANCHOR)
    obs.ingest((w,x) for w,c in cursors.items() for x in c['new_rows'])
    before=obs.project(roots)
    require(digest(before)==legacy_status['projection_digest'],'legacy continuation projection mismatch')
    proofs={}
    for path in sorted((folder/'counterparts').glob('*.json')):
        rec=read(path);e=rec['edge']
        require(path.stem==record_key(e),'counterpart filename mismatch')
        validate(rec,obs.rows.get(e['transaction']),md)
        proofs[rec['digest']]=rec
    prefixes=load_prefixes(folder/'peer-prefixes',proofs,md)
    recovered_activations=load_activations(folder/'peer-activations',prefixes,md)
    # All identity-supported complete prefixes are included in the combined
    # replay; only those ending after anchor can use the existing post-anchor
    # cursor without skipping pre-anchor rows. Never shift an old base head.
    bases={w:s for w,s in prefixes.items() if identity(s,recovered_activations.get(w))[0] is not None}
    holder_bases,holder_summary=holder_discovery(store,folder,md,target,set(states)|set(bases),center,alternate,
                                                 limit=0 if replay_only else 3)
    # Separate cursor namespace preserves the immutable base digest if a
    # holder candidate later also acquires a counterpart-pinned prefix.
    holder_live={w:s for w,s in holder_bases.items() if s['tip']['time']>ANCHOR}
    holder_dir=folder/'holder-accounts'
    holder_cursors=load(holder_dir,holder_live,set(holder_live),md)
    live={w:s for w,s in bases.items() if s['tip']['time']>ANCHOR}
    peer_dir=folder/'peer-accounts'
    peer_cursors=load(peer_dir,live,set(live),md)
    require(all(c['target']<=target for c in peer_cursors.values()),'peer continuation target rollback')
    previous_pages=sum(c['pages'] for c in peer_cursors.values())
    master_dir=folder/'master'
    master_status=checked(read(master_dir/'status.json'))
    require(master_status['master_digest']==md and master_status['target_timestamp']==target,'master continuation stale')
    master_cursor=load_master(master_dir,master)
    require(master_cursor['target']==master_status['cursor_target'],'master cursor status mismatch')
    emitted,_=messages_from(master_cursor['new_rows'])
    master_roots=set();receipt_count=0;pending_after_target=0;master_wallet_receipts=[]
    all_emissions={**historical_emissions,**emitted};all_receipts=dict(historical_receipts)
    require(len(all_emissions)==len(historical_emissions)+len(emitted),'duplicate master emission across anchor')
    for path in sorted((master_dir/'receipts').glob('*.json')):
        require(path.stem in emitted,'orphan master receipt')
        receipt = read(path)
        proof,row=receipt_proof(receipt,emitted[path.stem],md,target)
        receipt_count+=1
        if row['time']<=target:
            wallet = row['in']['destination']
            master_roots.add(wallet)
            all_receipts[path.stem] = proof
            if row['time'] > ANCHOR:
                master_wallet_receipts.append({'digest':receipt['digest'], 'edge':{'peer':wallet},
                                               'counterpart':row, 'target':row['time']})
        else:pending_after_target+=1
    require(receipt_count==master_status['verified_recipient_deliveries'],'master receipt status mismatch')

    master_bases, master_wallet_summary = acquire_master_wallets(
        folder, master_wallet_receipts, eligible | set(bases) | set(holder_bases), md, center, alternate,
        limit=0 if replay_only else 3)
    master_wallet_dir = folder/'master-wallet-accounts'
    master_wallet_cursors = load(master_wallet_dir, master_bases, set(master_bases), md)

    sources = {
        'peer': (live, peer_cursors, peer_dir, folder/'unified-pending.json'),
        'holder': (holder_live, holder_cursors, holder_dir, folder/'holder-cursor-pending.json'),
        'master': (master_bases, master_wallet_cursors, master_wallet_dir, folder/'master-wallet-cursor-pending.json'),
    }
    queues, failures_by_source = {}, {}
    previous_plan = previous_repair_plan(store,md)
    peer_weights = Counter()
    if previous_plan and previous_plan['target_timestamp']<=target:
        peer_weights.update(t['peer'] for t in previous_plan['tasks'] if t['route'] in
                            ('acquire_counterpart_prefix','refresh_peer_prefix'))
    now = int(time.time())
    for name, (base, saved, _, pending) in sources.items():
        old = checked(read(pending)) if pending.exists() else {'master_digest':md,'failures':{}}
        failures = dict(old['failures'])
        require(old['master_digest'] == md and set(failures) <= set(base),
                name + ' cursor pending identity mismatch')
        failures_by_source[name] = failures
        ready = []
        for wallet, prefix in base.items():
            current = saved[wallet] if wallet in saved else cursor(prefix)
            failure_at = failures.get(wallet, {}).get('at', 0)
            if next_target(current, target) is not None and now - failure_at >= 600:
                priority = (current['tip_reached'], -peer_weights[wallet] if name=='peer' else 0,
                            max(current['last_observed_at'], failure_at))
                ready.append((wallet, priority))
        queues[name] = sorted(ready, key=lambda item: (item[1], item[0]))

    deadline = time.monotonic() + seconds
    if center is request:
        center = partial(center, deadline=deadline)
    if alternate is tonapi_request:
        alternate = partial(alternate, deadline=deadline)
    attempts, writes, new_rows = Counter(), Counter(), Counter()
    stop = None
    for name, wallet in cursor_work(queues['peer'], queues['holder'], queues['master']):
        if sum(attempts.values()) >= limit:
            break
        if time.monotonic() >= deadline:
            stop = 'budget'
            break
        base, saved, directory, _ = sources[name]
        failures = failures_by_source[name]
        current = saved[wallet] if wallet in saved else cursor(base[wallet])
        attempts[name] += 1
        try:
            record, rows, complete = capture(wallet, current['prefix'], md, next_target(current, target), center, alternate)
            record = signed({**{k:v for k,v in record.items() if k != 'digest'}, 'observed_at':int(time.time())})
            advanced = apply(current, record, wallet, md)
            require(len(advanced['new_rows']) - len(current['new_rows']) == len(rows) and
                    advanced['tip_reached'] == complete, name + ' continuation replay differs')
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
            failures[wallet] = {'at':int(time.time()), 'reason':type(error).__name__ + ': ' + str(error)[:180]}
            if isinstance(error, OSError) and getattr(error, 'code', None) != 404:
                stop = type(error).__name__
                break
            continue
        path = directory / key(wallet) / f"page-{current['pages']:08d}.json"
        require(not path.exists(), name + ' continuation page already exists')
        path.parent.mkdir(parents=True, exist_ok=True)
        publish(record, path)
        saved[wallet] = advanced
        writes[name] += 1
        new_rows[name] += len(rows)
        failures.pop(wallet, None)
    for name, (base, saved, directory, pending) in sources.items():
        require(load(directory, base, set(base), md) == saved, name + ' continuation cold replay differs')
        if name != 'master' or base or pending.exists():
            publish(signed({'master_digest':md, 'failures':failures_by_source[name]}), pending)
    restored = peer_cursors
    included, conflicts = add_peers(obs, bases, restored)
    holder_included, holder_conflicts = add_peers(obs, holder_bases, holder_cursors)
    master_included, master_conflicts = add_peers(obs, master_bases, master_wallet_cursors)

    # Exact master receipts establish discovery roots, not permission to insert
    # isolated recipient rows into a complete account prefix.
    all_roots=roots|master_roots
    from_prefixes=obs.project(all_roots)
    verified_wallets=eligible | set(included) | set(holder_included) | set(master_included)
    counterpart_extensions=extend_counterparts(obs,verified_wallets,proofs.values(),target)
    after=obs.project(all_roots) if counterpart_extensions['appended_rows'] else from_prefixes
    counterpart_extensions['matched_deliveries_added']=after['matched_deliveries']-from_prefixes['matched_deliveries']
    if signed_blocks:
        anchor_directory, block_archive = signed_blocks
        evidence_digest, block_records, pages, indexed = replay_signed_blocks(anchor_directory,block_archive,obs.rows,target)
        proofs.update(block_records)
        signed_extensions = extend_counterparts(obs,verified_wallets,proofs.values(),target)
        advanced = obs.project(all_roots) if signed_extensions['appended_rows'] else after
        assert_preserved(after,advanced)
        counterpart_extensions['signed_block_evidence'] = {
            **signed_extensions,'digest':evidence_digest,'proved_counterparts':len(block_records),
            'matched_deliveries_added':advanced['matched_deliveries']-after['matched_deliveries']}
        after = advanced
        locations = block_archive/'predecessor-locations.json'
        supplemental = checked(read(locations))['transactions'] if locations.exists() else {}
        bridged, missing = signed_predecessor_bridges(pages,{**supplemental,**indexed},obs.rows,verified_wallets,target)
        extensions = extend_counterparts(obs,verified_wallets,[*proofs.values(),*bridged],target)
        advanced = obs.project(all_roots) if extensions['appended_rows'] else after
        assert_preserved(after,advanced)
        counterpart_extensions['signed_predecessor_evidence'] = {
            **extensions,'pages':len(pages),'missing_indexed_transactions':len(missing),
            'matched_deliveries_added':advanced['matched_deliveries']-after['matched_deliveries']}
        after = advanced
        requested = pending_pages(block_records,pages,obs.rows,verified_wallets)
        publish(signed({'version':1,'master_digest':md,'target_timestamp':target,'include_digest':evidence_digest,
                        'pages':requested,'metadata':missing}),block_archive/'predecessor-work.json')
    assert_preserved(before,after)
    assert_preserved(from_prefixes,after)
    journal=build_journal(obs,all_roots,all_emissions,all_receipts,target)
    holder_linked=[w for w in holder_included if w in journal['wallet_net_raw']]
    holder_record=signed({**holder_summary,'included_prefixes':len(holder_included),
                           'linked_prefixes':len(holder_linked),'linked_wallets':holder_linked,
                           'projection_conflicts':holder_conflicts,'cursor_attempts':attempts['holder'],
                           'cursor_new_envelopes':writes['holder'],'cursor_pending_failures':len(failures_by_source['holder']),
                           'cursor_count':len(holder_cursors),'projection_digest':digest(after)})
    publish(holder_record,folder/'holder-discovery-status.json')
    print('HOLDER DISCOVERY',json.dumps(holder_record,sort_keys=True),flush=True)
    preserve_journal(historical_journal,journal)
    replay_obs=Observations();items=list(obs.rows.values())
    replay_obs.ingest(reversed(items));replay_obs.ingest(items)
    repeated=build_journal(replay_obs,all_roots,dict(reversed(list(all_emissions.items()))),
                           dict(reversed(list(all_receipts.items()))),target)
    require(journal==repeated,'journal replay order or duplicate mismatch')
    require(journal['projection_digest']==digest(after),'journal projection mismatch')
    ledger_record=signed({'version':1,'anchor':ANCHOR,'master_digest':md,'target_timestamp':target,
                          'historical':compact_journal(historical_journal),'combined':compact_journal(journal),
                          'historical_postings_preserved':True,'duplicate_reverse_replay_equal':True,
                          'scope':'shadow delivery journal; no verified balances, supply, trade labels or PnL'})
    all_peer_cursors = verified_cursors((included, restored), (holder_included, holder_cursors),
                                        (master_included, master_wallet_cursors))
    plan=repair_plan(journal,obs,ANCHOR,states,cursors,all_peer_cursors,proofs)
    require(len(plan['tasks'])==len(journal['unresolved']),'ledger repair census mismatch')
    repair_record=signed({'version':1,'anchor':ANCHOR,'master_digest':md,'target_timestamp':target,
                          'ledger_digest':ledger_record['digest'],**plan})
    execution=capture_execution(folder,obs,plan,md,target,limit=0 if replay_only else 8,seconds=24)
    execution_record=signed({**execution,'ledger_digest':ledger_record['digest'],'repair_digest':repair_record['digest']})
    publish(execution_record,folder/'execution-status.json')
    print('EXECUTION EVIDENCE',json.dumps(execution_record,sort_keys=True),flush=True)
    publish(repair_record,folder/'ledger-repair.json')
    balance=signed({'version':1,'master_digest':md,'target_timestamp':target,'ledger_digest':ledger_record['digest'],
                    **balance_diagnostic(store,journal,states,cursors,all_peer_cursors,set(included)|set(holder_included)|set(master_included),ANCHOR,target)})
    publish(balance,folder/'balance-diagnostic.json')
    print('BALANCE DIAGNOSTIC',json.dumps({k:v for k,v in balance.items() if k!='discrepancies'},sort_keys=True),flush=True)
    economic=signed({'version':1,'master_digest':md,'target_timestamp':target,
                     'ledger_digest':ledger_record['digest'],**economic_bridge(store,after,obs.rows,target,raw_limit=raw_limit)})
    publish(economic,folder/'economic-status.json')
    print('ECONOMIC BRIDGE',json.dumps({k:v for k,v in economic.items() if k!='unbound_movement_examples'},sort_keys=True),flush=True)
    publish(ledger_record,folder/'ledger-status.json')
    print('LEDGER REPAIR',json.dumps({'routes':plan['route_counts'],'negative_accounts':len(plan['negative_net_accounts']),
          'negative_accounts_without_local_unresolved':plan['negative_accounts_without_local_unresolved']},sort_keys=True),flush=True)
    print('DELIVERY JOURNAL',json.dumps(ledger_record,sort_keys=True),flush=True)
    edges=frontier(obs,all_roots)
    observed_accounts={w for w,_ in obs.rows.values()}
    new_root_without_rows=master_roots-observed_accounts
    peer_record=signed({'version':1,'anchor':ANCHOR,'master_digest':md,'target_timestamp':target,
                        'projection_digest':digest(after),'edges':edges,
                        'scope':'unified prefix-backed unmatched messages; master receipt roots without rows require acquisition'})
    publish(peer_record,folder/'unified-frontier.json')
    summary={'version':1,'anchor':ANCHOR,'master_digest':md,'target_timestamp':target,
             'historical_and_regular_matched_deliveries':before['matched_deliveries'],
             'unified_matched_deliveries':after['matched_deliveries'],
             'additional_peer_or_root_deliveries':from_prefixes['matched_deliveries']-before['matched_deliveries'],
             'unique_normalized_rows':len(obs.rows),'linked_accounts':after['linked_accounts'],
             'counterpart_prefix_extensions':counterpart_extensions,
             'identity_supported_peer_prefixes':len(bases),'included_peer_prefixes':len(included),
             'peer_activation_states':len(recovered_activations),
             'peer_projection_conflicts':conflicts,'peer_prefixes_before_anchor_not_refreshed':len(bases)-len(live),
             'peer_cursors':len(restored),'peer_cursors_at_target':sum(c['tip_reached'] and c['target']==target for c in restored.values()),
             'peer_cursors_replayed_envelopes':previous_pages,'peer_cursor_new_envelopes':writes['peer'],
             'peer_cursor_new_rows':new_rows['peer'],'peer_cursor_total_rows':sum(len(c['new_rows']) for c in restored.values()),
             'peer_attempted':attempts['peer'],'peer_pending_failures':len(failures_by_source['peer']),
             'peer_failure_reasons':dict(Counter(x['reason'] for x in failures_by_source['peer'].values())),
             'holder_pending_failures':len(failures_by_source['holder']),
             'cursor_attempts_by_source':dict(attempts),
             'master_target_reached':master_status['target_reached'],'master_receipts_replayed':receipt_count,
             'master_new_roots':len(master_roots-roots),'master_roots_without_rows':len(new_root_without_rows),
             'master_receipts_after_target':pending_after_target,
             'master_wallet_prefixes':{**master_wallet_summary,'included':len(master_included),
                                       'projection_conflicts':master_conflicts},
             'master_wallet_pending_failures':master_wallet_summary['pending_failures']+len(failures_by_source['master']),'unified_frontier_edges':len(edges),
             'unified_frontier_peers':len({e['peer'] for e in edges}),
             'frontier_digest':peer_record['digest'],'projection_digest':digest(after),'ledger_digest':ledger_record['digest'],'ledger_repair_digest':repair_record['digest'],'execution_digest':execution_record['digest'],'balance_diagnostic_digest':balance['digest'],'holder_discovery_digest':holder_record['digest'],'economic_digest':economic['digest'],
             'cold_replay_equal':True,'stop_reason':stop,
             'scope':'unified shadow replay of compared account prefixes, exact counterpart extensions and master discovery roots; no common block completeness, historical owner continuity, balance or trade proof'}
    publish(signed({**summary,'included_wallets':included,'master_roots_without_rows_addresses':sorted(new_root_without_rows)}),folder/'unified-status.json')
    print('UNIFIED SHADOW',json.dumps(summary,sort_keys=True),flush=True)
    return summary

if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--store',type=Path,required=True)
    p.add_argument('--limit',type=int,default=6)
    p.add_argument('--seconds',type=int,default=40)
    p.add_argument('--raw-limit',type=int,choices=range(21),default=6,
                   help='maximum economic trace requests, or zero to replay only that stage')
    p.add_argument('--replay-only',action='store_true',help='Validate archived inputs without provider requests')
    p.add_argument('--signed-blocks',type=Path,nargs=2,metavar=('FINALITY_DIRECTORY','BLOCK_ARCHIVE'))
    a=p.parse_args()
    run(a.store,limit=a.limit,seconds=a.seconds,raw_limit=a.raw_limit,replay_only=a.replay_only,signed_blocks=a.signed_blocks)
