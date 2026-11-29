"""Verify historical JURY account states in pages linked to a proved wallet tip."""
import argparse
import fcntl
import json
import subprocess
import time
from collections import defaultdict
from pathlib import Path

from balance_boundary import history
from capture_shard_history import source
from continuation_shadow import require
from delivery_journal import signed_delta
from genesis_checkpoint import checked, signed
from indexer import digest, integer, publish
from provider import tonapi_request
from recovery import read


NODE = Path(__file__).with_name('reconstruct_wallet_code.cjs')


def shard_results(folder, queue):
    verified = set()
    if folder is None:
        return verified
    for file in folder.glob('*/progress.json'):
        progress = checked(read(file))
        require(progress['queue_digest'] == queue['digest'], 'shard archive belongs to another queue')
        for name, block in progress['blocks'].items():
            if block['verified']:
                report = checked(read(file.parent/name/'batch/report.json'))
                require(block['report_digest'] == report['digest'] and set(block['verified']) <= set(report['recovered']),
                        'shard result differs from its archived replay')
                verified.update(block['verified'])
    return verified


def wallet_inputs(historical, cohort):
    _, _, _, observations, ledger = historical
    deltas = defaultdict(int)
    for entry in ledger['journal']:
        for posting in entry['postings']:
            if posting['account'] in cohort:
                deltas[entry['tx'],posting['account']] += signed_delta(posting['delta_raw'])
    rows = defaultdict(list)
    for wallet, row in observations.rows.values():
        if wallet in cohort:
            rows[wallet].append(row)
    for wallet, chain in rows.items():
        balance = 0
        chain.sort(key=lambda row: row['lt'])
        for i, row in enumerate(chain):
            balance += deltas[row['tx'],wallet]
            require(balance >= 0, 'negative input wallet ledger balance')
            chain[i] = {**row, 'balance_after': str(balance), 'target': row['tx'] in cohort[wallet]}
    return rows


def next_page(args, wallet, directory, plan, index, prior, before, deadline, fetch):
    checkpoint = directory/f'page-{index:06d}.json'
    if not checkpoint.exists():
        raw = fetch(f'blockchain/accounts/{wallet}/transactions',
                    {'limit': 100, 'sort_order': 'desc', 'before_lt': before}, deadline=deadline)
        payload = [{'raw': tx['raw'], 'end_balance': str(integer(tx['end_balance']))} for tx in raw['transactions']]
        require(payload, 'provider returned no transactions before the expected wallet tip')
        publish(signed({'version': 1, 'plan_digest': plan['digest'],
                        'previous_digest': prior['digest'] if prior else None, 'transactions': payload}), checkpoint)
    command = ['node', str(NODE), str(args.boundary), str(directory/'plan.json'), str(checkpoint)]
    if prior:
        command.append(str(directory/f'report-{index-1:06d}.json'))
    try:
        result = checked(json.loads(subprocess.check_output(command)))
    except subprocess.CalledProcessError:
        candidate = checked(read(checkpoint))
        checkpoint.replace(directory/f"rejected-{candidate['digest']}.json")
        raise
    publish(result, directory/f'report-{index:06d}.json')
    return result


def run(args, fetch=tonapi_request):
    started = time.monotonic()
    deadline = started+args.seconds
    queue = checked(read(args.queue))
    boundary = checked(read(args.boundary/'plan.json'))
    historical = history(args.store)
    targets, _, fingerprint = source(queue, historical)
    snapshot = args.archive/'shard-snapshot.json'
    if snapshot.exists():
        saved = checked(read(snapshot))
        require(saved['queue_digest'] == queue['digest'], 'shard snapshot belongs to another queue')
        exclude = set(saved['verified'])
    else:
        exclude = shard_results(args.shards, queue)
        publish(signed({'queue_digest': queue['digest'], 'verified': sorted(exclude)}), snapshot)
    identity = signed({'version': 1, 'queue_digest': queue['digest'], 'source_digest': fingerprint,
                       'boundary_digest': boundary['digest'], 'shard_results_digest': digest(sorted(exclude))})
    head = args.archive/'queue.json'
    if head.exists():
        require(checked(read(head)) == identity, 'wallet archive belongs to a different input revision')
    else:
        publish(identity, head)
    cohort = defaultdict(dict)
    for group in targets.values():
        for tx, (wallet, lt) in group.items():
            if tx not in exclude:
                cohort[wallet][tx] = lt
    rows = wallet_inputs(historical, cohort)
    completed = set()
    already = 0
    pages = 0
    errors = []
    for wallet, pending in sorted(cohort.items(), key=lambda item: (-len(item[1]), item[0])):
        directory = args.archive/wallet.replace(':','_')
        progress = directory/'progress.json'
        old = checked(read(progress)) if progress.exists() else None
        verified = set(old['verified']) if old else set()
        require(verified <= pending.keys(), 'wallet checkpoint contains foreign transactions')
        already += len(verified)
        completed.update(verified)
        if len(verified) == len(pending) or pages >= args.pages or time.monotonic() >= deadline:
            continue
        plan = signed({'version': 1, 'wallet': wallet, 'boundary_digest': boundary['digest'], 'rows': rows[wallet]})
        directory.mkdir(exist_ok=True)
        plan_file = directory/'plan.json'
        if plan_file.exists():
            require(checked(read(plan_file)) == plan, 'wallet plan differs from the saved inputs')
        else:
            publish(plan, plan_file)
        if old:
            require(old['plan_digest'] == plan['digest'], 'wallet checkpoint belongs to another plan')
        index = old['pages'] if old else 0
        prior = checked(read(directory/f'report-{index-1:06d}.json')) if index else None
        if prior:
            require(prior['digest'] == old['report_digest'], 'wallet checkpoint differs from the last page')
        tip = boundary['wallet_tips'][wallet]
        next_lt = integer(prior['next']['lt']) if prior else tip['lt']
        bottom = min(pending.values())
        while pages < args.pages and time.monotonic() < deadline and next_lt >= bottom:
            pages += 1
            try:
                result = next_page(args, wallet, directory, plan, index, prior, next_lt+1, deadline, fetch)
            except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
                errors.append({'wallet': wallet, 'page': index, 'error': str(error)})
                break
            verified.update(result['recovered'])
            completed.update(result['recovered'])
            index += 1
            publish(signed({'plan_digest': plan['digest'], 'pages': index, 'verified': sorted(verified),
                            'report_digest': result['digest']}), progress)
            prior = result
            next_lt = integer(result['next']['lt'])
    count = sum(map(len, cohort.values()))
    report = signed({'version': 1, 'input_digest': identity['digest'], 'total': count, 'verified': len(completed),
        'newly_verified': len(completed)-already, 'remaining': count-len(completed),
        'pages_this_run': pages, 'errors': errors, 'elapsed_seconds': round(time.monotonic()-started, 3)})
    publish(report, args.archive/'status.json')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('store','boundary','queue','archive'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--shards', type=Path, help='Existing verified shard replay archive to exclude')
    parser.add_argument('--seconds', type=int, default=180)
    parser.add_argument('--pages', type=int, default=40)
    args = parser.parse_args()
    if not 1 <= args.pages <= 500 or args.seconds <= 0:
        parser.error('pages must be 1–500 and seconds must be positive')
    args.archive.mkdir(parents=True, exist_ok=True)
    with (args.archive/'.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(json.dumps(run(args)))
