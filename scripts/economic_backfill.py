"""Resume bounded acquisition from a queue signed by the economic shadow stage."""
import argparse
import json
import time
from functools import partial
from pathlib import Path

from dex_history import LIMIT, archive_batch, load_history
from economic_trace_store import archive_capture, capture_path, replay
from genesis_checkpoint import checked, signed
from indexer import hash_id, integer, publish
from provider import request, request_transaction_batch, tonapi_request
from recovery import read
from urllib.error import HTTPError

RAW_LIMIT = 100
PLAN_LIMIT = 400
NOT_FOUND_RETRY = 600


def plan_record(history_head, cutoff, traces, contracts):
    return signed({'version': 1, 'history_head': history_head, 'cutoff': cutoff,
                   'traces': [{'trace': t, 'after_digest': d} for t, d in traces],
                   'contracts': sorted(set(contracts))})


def validate_plan(plan):
    checked(plan)
    if plan['version'] != 1 or integer(plan['cutoff']) <= 0 or hash_id(plan['history_head']) != plan['history_head']:
        raise ValueError('invalid economic backfill scope')
    traces = [entry['trace'] for entry in plan['traces']]
    if len(traces) > PLAN_LIMIT or len(plan['contracts']) > LIMIT:
        raise ValueError('economic backfill plan exceeds limit')
    for hashes in (traces, plan['contracts']):
        if len(hashes) != len(set(hashes)) or any(hash_id(h) != h for h in hashes):
            raise ValueError('invalid economic backfill identities')
    for entry in plan['traces']:
        previous = entry['after_digest']
        if previous is not None and hash_id(previous) != previous:
            raise ValueError('invalid economic backfill cursor')
    return traces


def capture(folder, tonapi=tonapi_request, toncenter=request, *, limit=80, seconds=120):
    if not 1 <= limit <= RAW_LIMIT or not 0 < seconds <= 160:
        raise ValueError('invalid economic backfill budget')
    plan = read(folder / 'backfill-plan.json')
    traces = validate_plan(plan)
    heads = replay(folder, set(traces))
    progress_path = folder / 'backfill-progress.json'
    progress = checked(read(progress_path)) if progress_path.exists() else {}
    if progress.get('plan_digest') != plan['digest']:
        progress = {}
    completed = set(progress.get('completed', []))
    unavailable = dict(progress.get('unavailable', {}))
    if not (completed | set(unavailable)) <= set(traces):
        raise ValueError('economic backfill progress differs from plan')

    def save_progress():
        publish(signed({'version': 1, 'plan_digest': plan['digest'], 'completed': sorted(completed),
                        'unavailable': unavailable}), progress_path)

    start = time.monotonic()
    deadline = start + seconds
    if tonapi is tonapi_request:
        tonapi = partial(tonapi, deadline=deadline)
    if toncenter is request:
        toncenter = partial(toncenter, deadline=deadline)
    existing = load_history(folder)
    wanted = [h for h in plan['contracts'] if h not in existing]
    contract_rows = {}
    contract_error = None
    if wanted:
        try:
            contract_rows = archive_batch(folder, wanted, request_transaction_batch(toncenter, wanted), int(time.time()))
        except (OSError, ValueError, KeyError, TypeError) as ex:
            contract_error = type(ex).__name__ + ': ' + str(ex)[:160]

    attempts = responses = written = transferred = 0
    stop = None
    for entry in plan['traces']:
        trace = entry['trace']
        current = heads.get(trace)
        if trace in completed or (current and current['digest'] != entry['after_digest']):
            completed.add(trace)
            continue
        if int(time.time()) - unavailable.get(trace, 0) < NOT_FOUND_RETRY:
            continue
        if attempts >= limit or time.monotonic() >= deadline:
            stop = 'budget'
            break
        attempts += 1
        try:
            raw = tonapi('traces/' + trace, {})
        except (OSError, ValueError) as ex:
            if isinstance(ex, HTTPError) and ex.code == 404:
                unavailable[trace] = int(time.time())
                save_progress()
                continue
            stop = type(ex).__name__ + ': ' + str(ex)[:160]
            break
        head, added = archive_capture(folder, trace, raw, int(time.time()), current)
        responses += 1
        written += added
        transferred += capture_path(folder, trace, head['revision']).stat().st_size
        completed.add(trace)
        unavailable.pop(trace, None)
        save_progress()
    save_progress()
    report = signed({'version': 1, 'cutoff': plan['cutoff'], 'history_head': plan['history_head'],
                     'plan_digest': plan['digest'], 'raw_attempts': attempts, 'raw_responses': responses,
                     'raw_new_observations': written, 'raw_response_bytes': transferred,
                     'unprocessed_traces': len(traces) - len(completed), 'unavailable_traces': len(unavailable), 'stop_reason': stop,
                     'contract_rows': len(contract_rows), 'missing_contract_rows': len(wanted) - len(contract_rows),
                     'contract_error': contract_error, 'seconds': round(time.monotonic() - start, 3)})
    publish(report, folder / 'backfill-status.json')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=80)
    parser.add_argument('--seconds', type=int, default=120)
    args = parser.parse_args()
    folder = args.store / 'continuation/v1/economic-raw/v2'
    print(json.dumps(capture(folder, limit=args.limit, seconds=args.seconds), sort_keys=True), flush=True)
