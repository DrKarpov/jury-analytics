"""Verify historical JURY account states in pages linked to a proved wallet tip."""
import argparse
import base64
import fcntl
import json
import math
import subprocess
import time
from collections import defaultdict
from contextlib import contextmanager
from http.client import RemoteDisconnected
from pathlib import Path
from urllib.error import HTTPError, URLError

from balance_boundary import history
from capture_shard_history import source
from continuation_shadow import require
from delivery_journal import signed_delta
from genesis_checkpoint import checked, signed
from indexer import digest, integer, publish
from provider import LEGACY_BASE, retry_delay, tonapi_request, toncenter_request
from recovery import read


NODE = Path(__file__).with_name('reconstruct_wallet_code.cjs')


class PageRejected(ValueError):
    pass


def provider_backoff(error):
    if isinstance(error, HTTPError):
        if error.code not in (408, 429) and error.code < 500:
            return None
    elif not isinstance(error, (URLError, RemoteDisconnected, TimeoutError)):
        return None
    return max(30, math.ceil(retry_delay(error, 1)))


@contextmanager
def wallet_verifier(boundary):
    command = ['node', str(NODE), str(boundary), '--stream']
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        def verify(plan, page, prior):
            message = {'plan': str(plan), 'page': str(page), 'prior': str(prior) if prior else None}
            try:
                child.stdin.write(json.dumps(message)+'\n')
                child.stdin.flush()
            except BrokenPipeError as error:
                raise RuntimeError('wallet verifier terminated') from error
            line = child.stdout.readline()
            if not line:
                raise RuntimeError('wallet verifier terminated')
            response = json.loads(line)
            if 'error' in response:
                raise PageRejected(response['error'])
            return checked(response['result'])

        try:
            yield verify
        finally:
            child.stdin.close()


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


def fetch_page(provider, fetch, wallet, cursor, limit, deadline):
    if provider == 'toncenter-v2':
        tx_hash = base64.b64encode(bytes.fromhex(cursor['tx'])).decode()
        raw = toncenter_request(LEGACY_BASE, 'getTransactions', {'address': wallet, 'lt': cursor['lt'],
                               'hash': tx_hash, 'limit': limit, 'archival': 'true'}, deadline)
        require(raw.get('ok') is True, 'Toncenter archival transactions unavailable')
        return [{'raw': base64.b64decode(row['data'],validate=True).hex()} for row in raw['result']]
    raw = fetch(f'blockchain/accounts/{wallet}/transactions',
                {'limit': limit, 'sort_order': 'desc', 'before_lt': integer(cursor['lt'])+1}, deadline=deadline)
    return [{'raw': tx['raw'], 'end_balance': str(integer(tx['end_balance']))} for tx in raw['transactions']]


def next_page(wallet, directory, plan, index, prior, cursor, deadline, fetch, verify, limit, provider):
    checkpoint = directory/f'page-{index:06d}.json'
    if not checkpoint.exists():
        payload = fetch_page(provider,fetch,wallet,cursor,limit,deadline)
        require(payload, 'provider returned no transactions before the expected wallet tip')
        publish(signed({'version': 1, 'plan_digest': plan['digest'],
                        'previous_digest': prior['digest'] if prior else None, 'transactions': payload,
                        'provider': provider}), checkpoint)
    previous = directory/f'report-{index-1:06d}.json' if prior else None
    try:
        result = verify(directory/'plan.json', checkpoint, previous)
    except PageRejected:
        candidate = checked(read(checkpoint))
        checkpoint.replace(directory/f"rejected-{candidate['digest']}.json")
        raise
    publish(result, directory/f'report-{index:06d}.json')
    return result


def run(args, verify, fetch=tonapi_request):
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
    backoff = None
    for wallet, pending in sorted(cohort.items(), key=lambda item: (-len(item[1]), item[0])):
        directory = args.archive/wallet.replace(':','_')
        progress = directory/'progress.json'
        old = checked(read(progress)) if progress.exists() else None
        verified = set(old['verified']) if old else set()
        require(verified <= pending.keys(), 'wallet checkpoint contains foreign transactions')
        already += len(verified)
        completed.update(verified)
        if backoff or len(verified) == len(pending) or pages >= args.pages or time.monotonic() >= deadline:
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
        cursor = prior['next'] if prior else tip
        bottom = min(pending.values())
        while pages < args.pages and time.monotonic() < deadline and integer(cursor['lt']) >= bottom:
            pages += 1
            try:
                result = next_page(wallet, directory, plan, index, prior, cursor, deadline, fetch, verify,
                                   args.page_size,args.provider)
            except (OSError, ValueError, KeyError) as error:
                if not isinstance(error, TimeoutError) or time.monotonic() < deadline:
                    errors.append({'wallet': wallet, 'page': index, 'error': str(error)})
                    backoff = provider_backoff(error)
                break
            verified.update(result['recovered'])
            completed.update(result['recovered'])
            index += 1
            publish(signed({'plan_digest': plan['digest'], 'pages': index, 'verified': sorted(verified),
                            'report_digest': result['digest']}), progress)
            prior = result
            cursor = result['next']
    count = sum(map(len, cohort.values()))
    report = signed({'version': 1, 'input_digest': identity['digest'], 'total': count, 'verified': len(completed),
        'newly_verified': len(completed)-already, 'remaining': count-len(completed),
        'pages_this_run': pages, 'errors': errors, 'retry_after_seconds': backoff, 'provider': args.provider,
        'elapsed_seconds': round(time.monotonic()-started, 3)})
    publish(report, args.archive/'status.json')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('store','boundary','queue','archive'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--shards', type=Path, help='Existing verified shard replay archive to exclude')
    parser.add_argument('--seconds', type=int, default=180)
    parser.add_argument('--pages', type=int, default=40)
    parser.add_argument('--page-size', type=int, default=100, help='Maximum transactions in a provider page')
    parser.add_argument('--provider', choices=('tonapi','toncenter-v2'), default='tonapi')
    args = parser.parse_args()
    if not 1 <= args.pages <= 500 or not 1 <= args.page_size <= 100 or args.seconds <= 0:
        parser.error('pages must be 1–500, page-size 1–100 and seconds positive')
    args.archive.mkdir(parents=True, exist_ok=True)
    with (args.archive/'.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with wallet_verifier(args.boundary) as verify:
            print(json.dumps(run(args,verify)))
