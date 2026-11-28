"""Compare observed wallet nets with a two-provider current holder snapshot.

The inputs have distinct temporal scopes. Equality is diagnostic, never a
claim of block-pinned balances; a difference is not a proved accounting error.
"""
from collections import Counter
from continuation_shadow import require
from delivery_journal import signed_delta
from holder_state import validate
from genesis_checkpoint import checked
from indexer import digest,integer
from recovery import read

def coverage_targets(states,regular,peer,included,anchor):
    targets={w:anchor for w,s in states.items() if s['complete'] and s['rows']}
    for w,c in regular.items():
        if c['tip_reached']:targets[w]=max(targets.get(w,0),c['target'])
    for w in included:
        c=peer.get(w)
        if c and c['tip_reached']:targets[w]=max(targets.get(w,0),c['target'])
    return targets

def compare_nets(nets,targets,record,holder_status,cutoff):
    scope='diagnostic comparison with current positive wallet census; differing times, no common block proof or verified balance error'
    if record is None:
        return {'status':'holder_observation_missing','scope':scope}
    validate(record)
    require(holder_status.get('last_valid_digest')==record['digest'],'holder evidence status mismatch')
    h=record['observation']
    result={'holder_digest':record['digest'],'holder_status':holder_status.get('status'),
            'holder_started_at':h['started_at'],'holder_observed_at':h['observed_at'],
            'journal_cutoff':cutoff,'scope':scope}
    if 'wallets' not in h:return {**result,'status':'legacy_holder_observation_without_wallets'}
    current={x['wallet']:x for x in h['wallets']}
    rows=[]
    for w in sorted(set(nets)|set(current)):
        a=signed_delta(nets.get(w,'0'));b=integer(current[w]['balance_raw']) if w in current else 0
        if w not in nets:kind='positive_holder_not_in_journal'
        elif a<0:kind='negative_partial_net'
        elif a==b:kind='equal_observed_net'
        elif w not in current:kind='journal_nonzero_holder_absent'
        else:kind='different_observed_net'
        stamp=targets.get(w)
        rows.append({'wallet':w,'owner_observed':current[w]['owner'] if w in current else None,
                     'journal_observed_net_raw':str(a),'holder_observed_balance_raw':str(b),
                     'difference_raw':str(b-a),'kind':kind,'verified_cursor_target':stamp,
                     'cursor_reached_journal_cutoff':stamp is not None and stamp>=cutoff})
    discrepancies=[x for x in rows if x['kind']!='equal_observed_net']
    counts=Counter(x['kind'] for x in rows)
    return {**result,'status':'compared_distinct_temporal_scopes','wallet_union_count':len(rows),
            'journal_wallet_count':len(nets),'positive_holder_wallet_count':len(current),
            'comparison_counts':dict(counts),
            'positive_holders_equal_observed_net':sum(x['kind']=='equal_observed_net' and x['wallet'] in current for x in rows),
            'positive_holders_cursor_at_journal_cutoff':sum(x['wallet'] in current and x['cursor_reached_journal_cutoff'] for x in rows),
            'discrepant_wallets_cursor_at_journal_cutoff':sum(x['cursor_reached_journal_cutoff'] for x in discrepancies),
            'total_absolute_difference_raw':str(sum(abs(signed_delta(x['difference_raw'])) for x in rows)),
            'journal_total_raw':str(sum(signed_delta(v) for v in nets.values())),
            'holder_total_raw':h['supply_raw'],'comparison_digest':digest(rows),'discrepancies':discrepancies}

def run(store,journal,states,regular,peer,included,anchor,cutoff):
    path=store/'holders'/'latest.json';status=store/'holders'/'status.json'
    record=read(path) if path.exists() else None
    hstatus=read(status) if status.exists() else {}
    targets=coverage_targets(states,regular,peer,included,anchor)
    return compare_nets(journal['wallet_net_raw'],targets,record,hstatus,cutoff)

def previous_discrepancies(store,md,target):
    """Read a coherent previous diagnostic strictly as acquisition hints."""
    folder=store/'continuation'/'v1'
    paths=[folder/x for x in ('balance-diagnostic.json','ledger-status.json','unified-status.json')]
    if not all(p.exists() for p in paths):return [],None
    balance,ledger,unified=(checked(read(p)) for p in paths)
    require(balance['master_digest']==ledger['master_digest']==unified['master_digest']==md
            and balance['ledger_digest']==ledger['digest']==unified['ledger_digest']
            and balance['digest']==unified['balance_diagnostic_digest']
            and balance['target_timestamp']==ledger['target_timestamp']==unified['target_timestamp']
            and balance['target_timestamp']<=target,'balance priority evidence identity mismatch')
    if balance['status']!='compared_distinct_temporal_scopes' or balance['holder_status']!='observations_match':
        return [],None
    stamp=integer(balance['holder_observed_at'])
    require(stamp>=integer(balance['holder_started_at'])>0,'invalid balance hint observation time')
    rows=balance['discrepancies']
    require(len(rows)==len({x['wallet'] for x in rows}) and
            len(rows)==balance['wallet_union_count']-balance['comparison_counts'].get('equal_observed_net',0),
            'balance hint census mismatch')
    for x in rows:
        require(signed_delta(x['difference_raw'])==integer(x['holder_observed_balance_raw'])-
                signed_delta(x['journal_observed_net_raw']) and signed_delta(x['difference_raw'])!=0,
                'balance hint difference mismatch')
    return rows,stamp
