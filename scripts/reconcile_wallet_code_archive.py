"""Reconcile account-page checkpoints and prepare shard replay for exact-state misses."""
import argparse
import json
from collections import defaultdict
from pathlib import Path

from boundary_account_state import WALLET_CODE
from continuation_shadow import require
from genesis_checkpoint import checked, signed
from indexer import digest, integer, publish
from recovery import read


def wallet_coverage(directory, identity, expected, tip):
    plan = checked(read(directory/'plan.json'))
    progress = checked(read(directory/'progress.json'))
    require(directory.name == plan['wallet'].replace(':','_') and
            plan['boundary_digest'] == identity['boundary_digest'] and progress['plan_digest'] == plan['digest'],
            'saved wallet checkpoint belongs to another input')
    rows = {row['tx']: row for row in plan['rows']}
    require(len(rows) == len(plan['rows']) and {tx for tx, row in rows.items() if row['target']} == expected,
            'saved wallet targets differ from the queue')
    cursor = {'tx': tip['tx'], 'lt': str(tip['lt']), 'state': tip['state_after']}
    verified, unresolved, finality = set(), set(), set()
    count = integer(progress['pages'])
    previous = None
    authenticated = 0
    for index in range(count):
        page = checked(read(directory/f'page-{index:06d}.json'))
        report = checked(read(directory/f'report-{index:06d}.json'))
        require(page['plan_digest'] == report['plan_digest'] == plan['digest'] and
                page['previous_digest'] == report['previous_digest'] == previous and
                report['page_digest'] == page['digest'], 'saved account page or report lineage differs')
        size = len(page['transactions'])
        require(size == report['transactions'] and 0 < size <= 100, 'saved account page size differs')
        contains = set()
        for _ in range(size):
            row = rows[cursor['tx']]
            require(str(row['lt']) == cursor['lt'] and row['state_after'] == cursor['state'],
                    'saved account report crosses a history gap')
            if row['target']:
                contains.add(row['tx'])
            cursor = {'tx': row['previous_tx'] or '0'*64, 'lt': str(row['previous_lt']), 'state': row['state_before']}
        hits, misses = set(report['recovered']), set(report['unresolved'])
        require(report['code_hash'] == WALLET_CODE and len(hits) <= integer(report['exact']) <= size and
                (not report.get('targets_only') or report['exact'] == len(hits)), 'saved account report code count differs')
        require(report['next'] == cursor and not hits & misses and contains == hits | misses and
                not contains & (verified | unresolved), 'saved account report does not partition its target rows')
        verified.update(hits)
        unresolved.update(misses)
        finality.add(report['finality_digest'])
        authenticated += size
        previous = report['digest']
    require(count > 0 and previous == progress['report_digest'] and verified == set(progress['verified']),
            'saved wallet progress differs from its page reports')
    return verified, unresolved, finality, authenticated, count, previous


def reconcile(queue, archive, boundary):
    identity = checked(read(archive/'queue.json'))
    snapshot = checked(read(archive/'shard-snapshot.json'))
    require(identity['queue_digest'] == snapshot['queue_digest'] == queue['digest'] and
            identity['shard_results_digest'] == digest(snapshot['verified']) and
            identity['boundary_digest'] == boundary['digest'], 'wallet archive belongs to another queue or boundary')
    excluded = set(snapshot['verified'])
    targets = defaultdict(set)
    for interval in queue['intervals']:
        for wallet, rows in interval['wallets'].items():
            targets[wallet].update(rows)
    distinct = set().union(*targets.values())
    require(len(distinct) == sum(map(len, targets.values())) and excluded <= distinct, 'invalid queue target scope')
    verified, unresolved, finality = set(), set(), set()
    heads = {}
    authenticated = pages = 0
    for file in sorted(archive.glob('0_*/progress.json')):
        wallet = file.parent.name.replace('_',':')
        require(wallet in targets, 'foreign wallet in account archive')
        hits, misses, sources, txs, count, head = wallet_coverage(
            file.parent, identity, targets[wallet]-excluded, boundary['wallet_tips'][wallet])
        verified.update(hits)
        unresolved.update(misses)
        finality.update(sources)
        authenticated += txs
        pages += count
        heads[wallet] = head
    require(len(finality) <= 1, 'account reports use different masterchain proofs')
    result = signed({'version': 1, 'queue_digest': queue['digest'], 'input_digest': identity['digest'],
        'finality_digest': next(iter(finality), None), 'account_report_heads_digest': digest(heads),
        'total': len(distinct), 'previously_verified': len(excluded), 'verified_by_account_pages': len(verified),
        'unvisited': len(distinct-excluded-verified-unresolved), 'state_mismatches': len(unresolved),
        'remaining': len(distinct-excluded-verified), 'wallet_archives': len(heads), 'pages': pages,
        'authenticated_transactions': authenticated})
    fallback = []
    for interval in queue['intervals']:
        wallets = {wallet: [row for row in rows if row in unresolved] for wallet, rows in interval['wallets'].items()}
        wallets = {wallet: rows for wallet, rows in wallets.items() if rows}
        if wallets:
            fallback.append({'master_seqno': interval['master_seqno'], 'wallets': wallets})
    return result, signed({'version': 1, 'historical_cutoff': queue['historical_cutoff'],
        'master_digest': queue['master_digest'], 'account_coverage_digest': result['digest'], 'intervals': fallback})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--queue', required=True, type=Path)
    parser.add_argument('--archive', required=True, type=Path)
    parser.add_argument('--boundary', required=True, type=Path)
    parser.add_argument('--fallback', type=Path, help='Write only authenticated state mismatches to a shard queue')
    args = parser.parse_args()
    result, fallback = reconcile(checked(read(args.queue)), args.archive, checked(read(args.boundary/'plan.json')))
    if args.fallback:
        publish(fallback, args.fallback)
    print(json.dumps(result))
