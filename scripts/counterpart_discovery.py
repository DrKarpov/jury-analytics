"""Targeted counterpart capture for the post-anchor shadow frontier.

Both ends must agree on exact internal message and LT order. A captured
counterpart is evidence for discovery, not an account prefix or wallet balance.
"""
import argparse,base64,json,time
from collections import Counter, defaultdict
from functools import partial
from pathlib import Path
from continuation_shadow import require
from continuation_store import load,post_anchor_frontier
from genesis_checkpoint import ANCHOR,checked,signed,validate_master,validate_receipt
from indexer import hash_id,integer,publish
from provider import address,request,tonapi_request,paired,request_transaction_batch
from recovery import read
from wallet_history import compare,graph,load_wallets,successful,valid_internal

def edge_message(row,side,mid,wallet):
    require(side in ('incoming','outgoing'),'invalid edge side')
    messages=[row['in']] if side=='incoming' else row['out']
    matches=[m for m in messages if m and m['hash']==mid]
    require(len(matches)==1,'message not uniquely observed')
    m=matches[0]
    require(successful(row) and valid_internal(m,wallet,'destination' if side=='incoming' else 'source'),
            'unsuccessful or invalid endpoint')
    return m

def match_endpoints(edge,known,other,target):
    mid=edge['message'];side=edge['side'];wallet=edge['wallet'];peer=edge['peer']
    require(known['tx']==edge['transaction'] and known['lt']==integer(edge['lt'])
            and known['time']==edge['time'] and ANCHOR<known['time']<=target,'known endpoint identity mismatch')
    m=edge_message(known,side,mid,wallet)
    require(m['source' if side=='incoming' else 'destination']==peer and m['amount_raw']==edge['amount_raw'],
            'frontier message identity mismatch')
    opposite='outgoing' if side=='incoming' else 'incoming'
    n=edge_message(other,opposite,mid,peer)
    require(m==n,'counterpart message mismatch')
    require(0<other['time']<=target,'counterpart outside observation target')
    require(other['lt']<known['lt'] if side=='incoming' else known['lt']<other['lt'],'counterpart LT order mismatch')
    return other

def counterpart(edge,known,raw,target):
    rows=raw['center']['transactions']
    require(len(rows)==1,'counterpart not unique')
    return match_endpoints(edge,known,compare(rows[0],raw['alternate'],edge['peer']),target)

def fetch(edge,center,alternate):
    mid=edge['message'];encoded=base64.b64encode(bytes.fromhex(mid)).decode('ascii')
    direction='out' if edge['side']=='incoming' else 'in'
    params={'msg_hash':encoded,'direction':direction,'limit':2}
    if direction=='in':
        c,a=paired(lambda:center('transactionsByMessage',params),
                   lambda:alternate(f'blockchain/messages/{mid}/transaction',{}))
    else:
        c=center('transactionsByMessage',params)
        require(len(c['transactions'])==1,'counterpart sender not unique')
        tx=hash_id(c['transactions'][0]['hash'])
        a=alternate(f'blockchain/transactions/{tx}',{})
    return {'center':c,'alternate':a}


def locate_batch(edges, center):
    direction = 'out' if edges[0]['side'] == 'incoming' else 'in'
    matches = {edge['message']: [] for edge in edges}
    encoded = [base64.b64encode(bytes.fromhex(mid)).decode('ascii') for mid in matches]
    limit = len(encoded) * 2
    center_rows = center('transactionsByMessage', {'msg_hash': encoded, 'direction': direction, 'limit': limit})['transactions']
    require(len(center_rows) <= limit, 'counterpart location batch exceeds limit')
    for row in center_rows:
        messages = row['out_msgs'] if direction == 'out' else [row['in_msg']]
        found = {hash_id(message['hash']) for message in messages if message} & matches.keys()
        require(found, 'foreign transaction in counterpart location batch')
        for mid in found:
            matches[mid].append(row)
    # A full page cannot prove uniqueness. Retry only the incomplete lookups.
    return {mid: rows for mid, rows in matches.items() if len(rows) > 1 or (len(rows) == 1 and len(center_rows) < limit)}


class CounterpartBatch:
    """Keep two distinct providers while sharing requests within one bounded round."""

    def __init__(self, edges, center, alternate):
        self.center = center
        self.alternate = alternate
        self.edges = defaultdict(list)
        for edge in edges:
            self.edges[edge['side']].append(edge)
        self.located = {}
        self.wallet_pages = {}
        self.batch_fallbacks = Counter()

    def fetch(self, edge):
        side, mid, wallet = edge['side'], edge['message'], edge['peer']
        if side not in self.located:
            edges = self.edges[side]
            self.located[side] = {}
            if len(edges) > 1:
                try:
                    self.located[side] = locate_batch(edges, self.center)
                except (ValueError, KeyError, TypeError, AttributeError, IndexError):
                    # A malformed response cannot supply evidence. Try the
                    # individual lookups without repeating this failed batch.
                    self.batch_fallbacks['invalid_location_batch'] += 1
        located = self.located[side]
        if mid not in located:
            return fetch(edge, self.center, self.alternate)
        rows = located[mid]
        require(len(rows) == 1, 'counterpart not unique')
        row = rows[0]
        require(address(row['account']) == wallet, 'counterpart wallet differs')
        tx = hash_id(row['hash'])
        key = (side, wallet)
        if key not in self.wallet_pages:
            candidates = {hash_id(rows[0]['hash']): integer(rows[0]['lt']) for rows in located.values()
                          if len(rows) == 1 and address(rows[0]['account']) == wallet}
            self.wallet_pages[key] = {}
            if len(candidates) > 1:
                try:
                    self.wallet_pages[key] = self.wallet_page(wallet, candidates)
                except (ValueError, KeyError, TypeError, AttributeError, IndexError):
                    self.batch_fallbacks['invalid_wallet_page'] += 1
        other = self.wallet_pages[key].get(tx)
        if other is None:
            endpoint = f'blockchain/transactions/{tx}' if side == 'incoming' else f'blockchain/messages/{mid}/transaction'
            other = self.alternate(endpoint, {})
        return {'center': {'transactions': rows}, 'alternate': other}

    def wallet_page(self, wallet, candidates):
        lower, upper = min(candidates.values()), max(candidates.values())
        params = {'sort_order': 'asc', 'limit': 100, 'after_lt': lower - 1, 'before_lt': upper + 1}
        try:
            rows = self.alternate(f'blockchain/accounts/{wallet}/transactions', params)['transactions']
        except OSError as error:
            if getattr(error, 'code', None) != 404:
                raise
            return {}
        require(len(rows) <= params['limit'], 'counterpart wallet page exceeds limit')
        selected = {}
        for row in rows:
            tx = hash_id(row['hash'])
            if tx not in candidates:
                continue
            require(tx not in selected and integer(row['lt']) == candidates[tx], 'counterpart wallet page identity differs')
            selected[tx] = row
        return selected


def record_key(edge):
    require(edge['side'] in ('incoming','outgoing') and hash_id(edge['message'])==edge['message'],'invalid frontier identity')
    return edge['side']+'-'+edge['message']

def origin_row(edge, raw):
    rows = raw['center']['transactions']
    require(len(rows) == 1, 'unified origin is not unique')
    return compare(rows[0], raw['alternate'], edge['wallet'])


def fetch_origin(edge, center, alternate):
    tx = edge['transaction']
    primary, secondary = paired(
        lambda: request_transaction_batch(center, [tx]),
        lambda: alternate('blockchain/transactions/' + tx, {}),
    )
    return {'center': primary, 'alternate': secondary}


def validate(record,known,master_digest):
    checked(record)
    version=record['version']
    require(version in (1, 2) and record['anchor']==ANCHOR and record['master_digest']==master_digest,
            'counterpart record identity mismatch')
    edge=record['edge']
    if version == 2:
        original = (edge['wallet'], origin_row(edge, record['origin_raw']))
        require(known is None or known == original, 'unified origin differs from legacy replay')
        known = original
    require(known is not None and known[0]==edge['wallet'],'counterpart original endpoint absent')
    other=counterpart(edge,known[1],record['raw'],record['target'])
    require(other==record['counterpart'],'counterpart replay differs')
    return other


def active_frontier(folder, legacy, master_digest, target, historical, states, cursors, known=None):
    active = {record_key(e): e for e in legacy}
    path = folder / 'unified-frontier.json'
    status_path = folder / 'unified-status.json'
    if not path.exists() and not status_path.exists():
        return active, set()
    require(path.exists() and status_path.exists(), 'incomplete unified frontier checkpoint')
    frontier, status = checked(read(path)), checked(read(status_path))
    require(frontier['version'] == status['version'] == 1 and
            frontier['anchor'] == status['anchor'] == ANCHOR and
            frontier['master_digest'] == status['master_digest'] == master_digest and
            frontier['target_timestamp'] == status['target_timestamp'] <= target and
            frontier['projection_digest'] == status['projection_digest'] and
            frontier['digest'] == status['frontier_digest'], 'unified frontier checkpoint identity mismatch')
    extras = {}
    seen = set()
    for edge in frontier['edges']:
        key = record_key(edge)
        require(key not in seen and ANCHOR < edge['time'] <= frontier['target_timestamp'],
                'duplicate or out-of-scope unified frontier edge')
        seen.add(key)
        if key in active:
            require({k: v for k, v in active[key].items() if k != 'peer_state'} == edge,
                    'legacy and unified frontier differ')
        else:
            extras[key] = edge
    if not extras:
        return active, set()
    # The previous unified checkpoint may contain an edge already closed by
    # the current regular cursor. Index exact comparable messages by side.
    messages_of_interest = {edge['message'] for edge in extras.values()}
    observed = {}
    for wallet, row in (known or {}).values():
        if not successful(row) or row['time'] > target:
            continue
        for side, messages, direction in (('incoming', [row['in']], 'destination'),
                                          ('outgoing', row['out'], 'source')):
            for msg in messages:
                if msg and msg['hash'] in messages_of_interest and valid_internal(msg, wallet, direction):
                    observed.setdefault((side, msg['hash']), []).append((wallet, row, msg))
    extra = set()
    for key, edge in extras.items():
        side = edge['side']
        opposite = 'outgoing' if side == 'incoming' else 'incoming'
        endpoints = observed.get((side, edge['message']), [])
        peers = observed.get((opposite, edge['message']), [])
        if len(endpoints) == len(peers) == 1:
            wallet, row, msg = endpoints[0]
            peer, peer_row, peer_msg = peers[0]
            if ((wallet, row['tx'], peer) == (edge['wallet'], edge['transaction'], edge['peer'])
                    and msg == peer_msg and msg['amount_raw'] == edge['amount_raw']
                    and row['lt'] == integer(edge['lt']) and row['time'] == edge['time'] and
                    (peer_row['lt'] < row['lt'] if side == 'incoming' else row['lt'] < peer_row['lt'])):
                continue
        peer = edge['peer']
        peer_state = ('has_continuation_cursor' if peer in cursors else
                      'historical_prefix_complete' if states.get(peer, {}).get('complete') else
                      'historical_candidate' if peer in historical else 'not_in_historical_graph')
        active[key] = {**edge, 'peer_state': peer_state}
        extra.add(key)
    return active, extra

def run(store,center=request,alternate=tonapi_request,limit=20,seconds=80):
    require(1<=limit<=40 and 1<=seconds<=180,'invalid counterpart budget')
    g=store/'genesis'/'v1';master=read(g/'master.json');md=master['digest'];messages=validate_master(master)
    roots=set()
    for path in sorted((g/'receipts').glob('*.json')):
        q=validate_receipt(read(path),messages[path.stem],md)
        if integer(q['recipient_at'])<=ANCHOR:roots.add(q['wallet'])
    states=load_wallets(g/'wallet-history',md)
    linked,historical,_,_=graph(states,roots)
    eligible={w for w in linked if states.get(w,{}).get('complete') and states[w]['rows']}
    folder=store/'continuation'/'v1';status=checked(read(folder/'status.json'))
    frontier=checked(read(folder/'frontier.json'));target=status['target_timestamp']
    require(status['master_digest']==frontier['master_digest']==md and status['anchor']==frontier['anchor']==ANCHOR
            and status['frontier_digest']==frontier['digest'] and target==frontier['target_timestamp'],
            'frontier checkpoint identity mismatch')
    cursors=load(folder/'accounts',states,eligible,md)
    rebuilt=post_anchor_frontier(states,cursors,roots)
    require(all(frontier[k]==v for k,v in rebuilt.items()),'frontier replay mismatch')
    known={r['tx']:(w,r) for w,s in states.items() for r in s['rows']}
    known.update({r['tx']:(w,r) for w,c in cursors.items() for r in c['new_rows']})
    dest=folder/'counterparts';dest.mkdir(exist_ok=True)
    records={}
    for path in sorted(dest.glob('*.json')):
        rec=read(path);edge=rec['edge'];k=record_key(edge)
        require(path.stem==k,'counterpart filename mismatch')
        validate(rec,known.get(edge['transaction']),md)
        records[k]=rec
    old_count=len(records)
    active, unified_keys = active_frontier(folder, frontier['edges'], md, target, historical, states, cursors, known)
    pending=folder/'counterpart-pending.json'
    old=checked(read(pending)) if pending.exists() else {'master_digest':md,'anchor':ANCHOR,'failures':{}}
    require(old['master_digest']==md and old['anchor']==ANCHOR,'counterpart pending identity mismatch')
    failures={k:v for k,v in old['failures'].items() if k in active and k not in records}
    now=int(time.time())
    # Prefer previously unseen peers, then alternate receipt/sender lookups.
    todo=[e for k,e in active.items() if k not in records and now-failures.get(k,{}).get('at',0)>=600]
    todo.sort(key=lambda e:(e['peer_state']!='not_in_historical_graph',failures.get(record_key(e),{}).get('at',0),e['time'],e['message']))
    lanes = [[e for e in todo if e['side'] == side and (record_key(e) in unified_keys) == unified]
             for side in ('outgoing', 'incoming') for unified in (False, True)]
    ordered=[]
    for i in range(max(map(len,lanes),default=0)):
        for lane in lanes:
            if i<len(lane):ordered.append(lane[i])
    deadline=time.monotonic()+seconds
    if center is request:center=partial(center,deadline=deadline)
    if alternate is tonapi_request:alternate=partial(alternate,deadline=deadline)
    attempted=unified_attempted=0;stop=None
    selected=ordered[:limit]
    batch=CounterpartBatch(selected,center,alternate)
    for e in selected:
        if time.monotonic()>=deadline:stop='budget';break
        k=record_key(e);attempted+=1
        unified_attempted += k in unified_keys
        try:
            original = known.get(e['transaction'])
            origin = {}
            if original is None:
                require(k in unified_keys, 'legacy origin endpoint absent')
                origin_raw = fetch_origin(e, center, alternate)
                original = (e['wallet'], origin_row(e, origin_raw))
                origin = {'origin_raw': origin_raw}
            raw=batch.fetch(e)
            other=counterpart(e,original[1],raw,target)
            rec=signed({'version':2 if origin else 1,'anchor':ANCHOR,'master_digest':md,'target':target,
                        'edge':e,'raw':raw,'counterpart':other,'observed_at':int(time.time()),**origin})
            validate(rec,known.get(e['transaction']),md)
        except OSError as error:
            failures[k]={'at':int(time.time()),'reason':type(error).__name__+': '+str(error)[:180]}
            # An individual missing message is not a global transport outage.
            if getattr(error,'code',None)==404:continue
            stop=type(error).__name__;break
        except (ValueError,KeyError,TypeError,AttributeError,IndexError) as error:
            failures[k]={'at':int(time.time()),'reason':str(error)[:200]};continue
        path=dest/(k+'.json')
        require(not path.exists(),'immutable counterpart already exists')
        publish(rec,path);records[k]=rec;failures.pop(k,None)
    # Revalidate all persisted observations. Do not inject isolated rows into
    # account-chain cursors or the canonical ledger until prefix continuity.
    for k,rec in records.items():
        saved=read(dest/(k+'.json'))
        require(saved==rec,'counterpart persistence mismatch')
        validate(saved,known.get(rec['edge']['transaction']),md)
    confirmed=set(active)&set(records)
    new_peers={active[k]['peer'] for k in confirmed if active[k]['peer_state']=='not_in_historical_graph'}
    summary={'version':1,'anchor':ANCHOR,'master_digest':md,'target_timestamp':target,
             'frontier_digest':frontier['digest'],'frontier_edges':len(active),
             'legacy_frontier_edges':len(frontier['edges']), 'unified_only_frontier_edges':len(unified_keys),
             'unified_only_attempted':unified_attempted, 'unified_only_confirmed':len(confirmed & unified_keys),
             'replayed_records':old_count,'persisted_records':len(records),'new_records':len(records)-old_count,
             'attempted_this_run':attempted,'confirmed_current_frontier_edges':len(confirmed),
             'batch_fallbacks':dict(batch.batch_fallbacks),
             'confirmed_by_side':dict(Counter(active[k]['side'] for k in confirmed)),
             'confirmed_peer_accounts':len({active[k]['peer'] for k in confirmed}),
             'confirmed_peers_absent_from_historical_graph':len(new_peers),
             'remaining_current_frontier_edges':len(active)-len(confirmed),
             'pending_failure_edges':len(failures),'failure_reasons':dict(Counter(x['reason'] for x in failures.values())),
             'stop_reason':stop,'scope':'exact isolated two-provider counterpart observations; no wallet prefix, owner, balance, global discovery or public trade proof'}
    publish(signed({'anchor':ANCHOR,'master_digest':md,'failures':failures}),pending)
    publish(signed(summary),folder/'counterpart-status.json')
    print('COUNTERPART DISCOVERY',json.dumps(summary,sort_keys=True),flush=True)
    return summary

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--store',type=Path,required=True);p.add_argument('--limit',type=int,default=20);p.add_argument('--seconds',type=int,default=80);a=p.parse_args();run(a.store,limit=a.limit,seconds=a.seconds)
