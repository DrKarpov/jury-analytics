"""Advance a saved queue of historical wallet-code proofs with a bounded RPC budget."""
import argparse
import fcntl
import json
import re
import subprocess
import time
from collections import defaultdict
from functools import partial
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote

from balance_boundary import history, load_boundary
from boundary_account_state import block_id, block_parameter
from capture_boundary_finality import capture as finality_candidate
from capture_shard_batch import interval_catalog, locked_capture
from capture_wallet_intermediate import config_at, lookup_header
from continuation_shadow import require
from genesis_checkpoint import ANCHOR, checked, signed
from indexer import digest, integer, publish
from provider import (LEGACY_BASE, address, masterchain_signatures, paired, request,
                      tonapi_request, toncenter_request, transactions_by_hash)
from recovery import read


FINALITY = Path(__file__).with_name('verify_boundary_finality.cjs')
RECOVERABLE = (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError)


def save(path, values):
    publish(signed(values), path)


def source(queue, historical):
    master_digest, _, _, observations, _ = historical
    require(queue['version'] == 1 and queue['historical_cutoff'] == ANCHOR and
            queue['master_digest'] == master_digest, 'queue and historical source differ')
    targets = {}
    rows = {row['tx']: (wallet, row) for wallet, row in observations.rows.values()}
    for item in queue['intervals']:
        seq = item['master_seqno']
        require(type(seq) is int and seq > 1 and seq not in targets, 'invalid or repeated master interval')
        group = targets.setdefault(seq, {})
        for wallet, ids in item['wallets'].items():
            for tx in ids:
                known_wallet, row = rows.get(tx, (None, {}))
                require(tx not in group and known_wallet == wallet and row['mc_seqno'] == seq and
                        row['after'] == 'active' and row['code_after'] is None, 'invalid queued transaction')
                group[tx] = (wallet, row['lt'])
        require(group, 'empty master interval')
    prefixes = {seq: defaultdict(list) for seq in targets}
    for wallet, row in rows.values():
        if row['mc_seqno'] in prefixes:
            prefixes[row['mc_seqno']][wallet].append(row)
    # Keep the provenance stable when independent observations arrive in a different order.
    fingerprint = digest([[seq, {wallet: sorted(items, key=lambda row: row['lt'])
                                 for wallet, items in prefixes[seq].items()}] for seq in sorted(prefixes)])
    return targets, prefixes, fingerprint


def route_key(ref):
    wc, shard, seq = ref['workchain'], ref['shard'], ref['seqno']
    require(type(wc) is int and wc == 0 and isinstance(shard, str) and
            re.fullmatch('[0-9a-f]{16}', shard) and int(shard, 16) > 0 and
            type(seq) is int and seq > 0, 'invalid shard reference')
    return wc, shard, seq


def fetch_routes(center, targets, entries):
    """Request route hints across intervals while binding hash, account, LT and master sequence."""
    pending = [(seq, tx) for seq, entry in entries.items()
               for tx in targets[seq] if tx not in entry['routes']]
    for start in range(0, len(pending), 64):
        batch = pending[start:start+64]
        observed = transactions_by_hash(center, [tx for _, tx in batch])
        changed = set()
        verified = []
        for seq, tx in batch:
            row = observed.get(tx)
            if row is None:
                continue
            wallet, lt = targets[seq][tx]
            require((address(row['account']), integer(row['lt']), integer(row['mc_block_seqno'])) ==
                    (wallet, lt, seq), 'provider transaction identity differs from history')
            wc, shard, shard_seq = route_key(row['block_ref'])
            verified.append((seq, tx, {'workchain': wc, 'shard': shard, 'seqno': shard_seq}))
        for seq, tx, ref in verified:
            entries[seq]['routes'][tx] = ref
            changed.add(seq)
        yield changed


def block_evidence(folder, key, center, alternate, legacy, deadline):
    wc, shard, seq = key
    master = int(folder.name)
    directory = folder / f'{wc}-{shard}-{seq}'
    directory.mkdir(exist_ok=True)
    context, proof = directory/'evidence.json', directory/'shard-proof.json'
    boc = directory/'full-shard-block.boc'
    config_file = folder/'config.json'
    if not context.exists():
        if not config_file.exists():
            header, config = paired(lambda: lookup_header(alternate, wc, shard, seq),
                                    lambda: config_at(legacy, master-1))
            save(config_file, {'seqno': master-1, 'config': config})
        else:
            cached = checked(read(config_file))
            require(cached['seqno'] == master-1, 'saved TVM configuration belongs to a different interval')
            config = cached['config']
            header = lookup_header(alternate, wc, shard, seq)
        save(context, {'version': 1, 'block': header, 'config': config, 'config_master_seqno': master-1})
    context_data = checked(read(context))
    block = block_id(context_data['block'])
    require(route_key(block) == key and context_data['config_master_seqno'] == master-1,
            'saved shard context differs from its route')
    identifier = quote(block_parameter(block), safe='')
    boundary, _ = load_boundary(folder, master, center, alternate, capture=True)
    if not proof.exists():
        reply = alternate('liteserver/get_shard_block_proof/'+identifier, {})
        require(block_id(reply['masterchain_id']) == block_id(boundary), 'shard proof belongs to a different master block')
        publish(reply, proof)
    if not boc.exists():
        reply = alternate('liteserver/get_block/'+identifier, {})
        raw = bytes.fromhex(reply['data'])
        require(block_id(reply['id']) == block and sha256(raw).hexdigest() == block['file_hash'],
                'provider full shard BOC differs from its block reference')
        temporary = boc.with_suffix('.tmp')
        temporary.write_bytes(raw)
        temporary.replace(boc)
    if not (folder/'finality.json').exists():
        candidate = folder/'finality-candidate.json'
        if not candidate.exists():
            evidence = finality_candidate(folder, center, alternate,
                lambda seqno, **opts: masterchain_signatures(seqno, deadline=min(deadline, opts['deadline'])))
            publish(evidence, candidate)
        try:
            subprocess.run(['node', str(FINALITY), str(folder), str(candidate)], check=True, stdout=subprocess.DEVNULL)
        except subprocess.CalledProcessError:
            rejected = candidate.with_name(f'finality-rejected-{sha256(candidate.read_bytes()).hexdigest()}.json')
            candidate.replace(rejected)
            raise
    return context, proof, boc, directory/'batch', context_data['digest']


def checkpoint(archive, seq, queue_digest, targets):
    path = archive / str(seq) / 'progress.json'
    if not path.exists():
        return {'queue_digest': queue_digest, 'master_seqno': seq, 'routes': {}, 'blocks': {}}
    data = checked(read(path))
    require(data['queue_digest'] == queue_digest and data['master_seqno'] == seq and
            data['routes'].keys() <= targets.keys(), 'progress belongs to a different queue interval')
    routes = defaultdict(set)
    for tx, ref in data['routes'].items():
        routes[block_name(route_key(ref))].add(tx)
    require(all(key in routes and len(set(record['verified'])) == len(record['verified']) and
                set(record['verified']) <= routes[key]
                for key, record in data['blocks'].items()), 'progress contains a foreign transaction')
    return {key: value for key, value in data.items() if key != 'digest'}


def block_name(key):
    return '-'.join(map(str, key))


def recovered(entry):
    return sum(len(block['verified']) for block in entry['blocks'].values())


def advance(args, *, load_history=history, center=request, alternate=tonapi_request, legacy=toncenter_request,
            prepare=block_evidence, replay=locked_capture):
    started = time.monotonic()
    deadline = started+args.seconds
    queue = checked(read(args.queue))
    targets, prefixes, fingerprint = source(queue, load_history(args.store))
    folder = args.archive
    head = folder/'queue.json'
    identity = signed({'version': 1, 'queue_digest': queue['digest'], 'source_digest': fingerprint})
    if head.exists():
        require(checked(read(head)) == identity, 'archive belongs to a different queue or source revision')
    else:
        publish(identity, head)
    sequences = list(targets)
    positions = {seq: index for index, seq in enumerate(sequences)}
    state = {seq: checkpoint(folder, seq, queue['digest'], targets[seq]) for seq in sequences}
    before = sum(map(recovered, state.values()))
    cursor = folder/'cursor.json'
    saved_cursor = checked(read(cursor)) if cursor.exists() else {'next': 0, 'queue_digest': queue['digest']}
    start = saved_cursor['next']
    require(saved_cursor['queue_digest'] == queue['digest'] and type(start) is int and 0 <= start <= len(sequences),
            'invalid archive cursor')
    order = sequences[start:]+sequences[:start]
    selected = [seq for seq in order if recovered(state[seq]) < len(targets[seq])][:args.intervals]
    center, alternate = partial(center, deadline=deadline), partial(alternate, deadline=deadline)
    legacy = partial(legacy, LEGACY_BASE, deadline=deadline)
    errors = []
    visited = 0

    def persist(seq):
        path = folder/str(seq)
        path.mkdir(exist_ok=True)
        save(path/'progress.json', state[seq])

    try:
        for updated in fetch_routes(center, targets, {seq: state[seq] for seq in selected}):
            for seq in updated:
                persist(seq)
    except RECOVERABLE as error:
        errors.append({'phase': 'routes', 'error': str(error)})

    for seq in selected:
        if time.monotonic() >= deadline:
            break
        entry = state[seq]
        initial = recovered(entry)
        groups = defaultdict(set)
        for tx, ref in entry['routes'].items():
            groups[route_key(ref)].add(tx)
        for key, ids in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
            name = block_name(key)
            previous = set(entry['blocks'].get(name, {}).get('verified', []))
            if previous == ids or time.monotonic() >= deadline:
                continue
            try:
                context, proof, boc, archive, context_digest = prepare(folder/str(seq), key, center, alternate, legacy, deadline)
                catalog = interval_catalog(queue['master_digest'], seq, context_digest, prefixes[seq])
                options = argparse.Namespace(store=args.store, boc=boc, context=context, shard_proof=proof,
                                             master_archive=folder/str(seq), archive=archive, limit=64)
                result = replay(options, catalog=catalog, deadline=deadline)
                verified = ids & set(result['recovered'])
                require(previous <= verified, 'replay lost previously verified transactions')
                entry['blocks'][name] = {'verified': sorted(verified), 'report_digest': result['digest']}
                persist(seq)
            except RECOVERABLE as error:
                record = entry['blocks'].setdefault(name, {'verified': []})
                record['error'] = str(error)
                persist(seq)
                errors.append({'phase': 'replay', 'master_seqno': seq, 'shard_seqno': key[2], 'error': str(error)})
        # Finish an interrupted interval while rotating past repeated stalls.
        done = recovered(entry)
        resume = (time.monotonic() >= deadline and done < len(targets[seq]) and
                  (saved_cursor.get('interrupted') != seq or done > initial))
        save(cursor, {'next': positions[seq]+int(not resume), 'queue_digest': queue['digest'],
                      'interrupted': seq if resume else None})
        visited += 1

    total = sum(map(len, targets.values()))
    done = sum(map(recovered, state.values()))
    result = signed({'version': 1, 'queue_digest': queue['digest'], 'source_digest': fingerprint,
        'total': total, 'verified': done, 'remaining': total-done, 'newly_verified': done-before,
        'missing_routes': total-sum(len(entry['routes']) for entry in state.values()),
        'completed_intervals': sum(recovered(state[seq]) == len(targets[seq]) for seq in sequences),
        'visited_this_run': visited, 'errors': errors, 'elapsed_seconds': round(time.monotonic()-started, 3)})
    publish(result, folder/'status.json')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('store', 'queue', 'archive'):
        parser.add_argument('--'+flag, required=True, type=Path)
    parser.add_argument('--intervals', type=int, default=8, help='Maximum master intervals per run')
    parser.add_argument('--seconds', type=int, default=240, help='RPC time budget in seconds')
    args = parser.parse_args()
    if not 1 <= args.intervals <= 64 or args.seconds < 1:
        parser.error('intervals must be 1–64 and seconds must be positive')
    args.archive.mkdir(parents=True, exist_ok=True)
    with (args.archive/'.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        print(json.dumps(advance(args)))


if __name__ == '__main__':
    main()
