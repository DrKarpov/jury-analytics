"""Compare observed wallet nets with a two-provider current holder snapshot.

The inputs have distinct temporal scopes. Equality is diagnostic, never a
claim of block-pinned balances; a difference is not a proved accounting error.
"""
from collections import Counter
from continuation_shadow import require
from delivery_journal import signed_delta
from holder_state import validate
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
