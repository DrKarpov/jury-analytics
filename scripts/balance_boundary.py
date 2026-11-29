"""Reconcile historical JURY account states on one corroborated master block."""
import argparse
import json
import time
from collections import Counter, defaultdict
from functools import partial
from pathlib import Path
from urllib.parse import quote

from boundary_account_state import block_id, block_parameter, inspect_account, MASTER_SHARD
from canonical_movements import Observations
from continuation_shadow import require
from delivery_journal import MASTER_ACCOUNT, build, signed_delta
from genesis_checkpoint import ANCHOR, checked, signed, validate_master, validate_receipt
from indexer import TOKEN, digest, integer, publish
from master_continuation import base_state
from provider import paired, request, tonapi_request
from recovery import read
from wallet_history import graph, key, load_wallets

QUEUE_RETRY_SECONDS = 600
DEFAULT_WORK = 30
MAX_WORK = 100


def block_boundary(primary, alternate):
    rows = primary['blocks']
    require(len(rows) == 1, 'nonunique primary master block')
    c = block_id(rows[0])
    a = block_id(alternate)
    require(c == a and c['workchain'] == -1 and c['shard'] == MASTER_SHARD and
            integer(rows[0]['gen_utime']) == integer(alternate['gen_utime']),
            'provider master block mismatch')
    stamp = integer(alternate['gen_utime'])
    require(0 < stamp <= ANCHOR, 'master block after historical anchor')
    return {**c, 'time':stamp}


def load_boundary(folder, seqno, center, alternate, *, capture):
    path = folder / 'block.json'
    if not path.exists():
        require(capture, 'block evidence missing')
        identifier = quote(f'(-1,{MASTER_SHARD},{seqno})', safe='')
        primary, secondary = paired(
            lambda: center('blocks', {'workchain':-1, 'shard':MASTER_SHARD, 'seqno':seqno, 'limit':2}),
            lambda: alternate('blockchain/blocks/' + identifier, {}),
        )
        boundary = block_boundary(primary, secondary)
        require(boundary['seqno'] == seqno, 'unexpected master block sequence')
        folder.mkdir(parents=True, exist_ok=True)
        publish(signed({'version':1, 'boundary':boundary, 'center':primary, 'alternate':secondary}), path)
    record = checked(read(path))
    boundary = block_boundary(record['center'], record['alternate'])
    require(record['version'] == 1 and boundary == record['boundary'] and boundary['seqno'] == seqno,
            'saved block evidence mismatch')
    return boundary, record['digest']


def journal_at_block(journal, wallet_tips, transaction_blocks, seqno):
    balances = defaultdict(int)
    for entry in journal:
        if entry['kind'] != 'master_distribution_send' and transaction_blocks[entry['tx']] > seqno:
            continue
        for posting in entry['postings']:
            balances[posting['account']] += signed_delta(posting['delta_raw'])
    require(sum(balances.values()) == 0, 'block postings do not balance')
    mint = -balances.pop(MASTER_ACCOUNT, 0)
    inflight = {account:amount for account, amount in balances.items() if account.startswith('transit:') and amount}
    require(all(amount > 0 for amount in inflight.values()), 'block has receipt before send')
    require(all(account in wallet_tips or account.startswith('transit:') for account in balances),
            'block posting has no replayed wallet')
    wallet_amounts = {wallet:str(balances[wallet]) for wallet in sorted(wallet_tips)}
    require(sum(map(signed_delta, wallet_amounts.values())) + sum(inflight.values()) == mint,
            'wallet and transit balances differ from master distributions')
    return {'wallet_balances':wallet_amounts, 'inflight_raw':str(sum(inflight.values())),
            'inflight_messages':len(inflight), 'master_distributions_raw':str(mint)}


def history(store):
    genesis = store/'genesis'/'v1'
    master = read(genesis/'master.json')
    all_emissions = validate_master(master)
    emissions = {mid:msg for mid, msg in all_emissions.items() if not msg['master_aborted']}
    receipts = {}
    for path in sorted((genesis/'receipts').glob('*.json')):
        proof = validate_receipt(read(path), emissions[path.stem], master['digest'])
        if integer(proof['recipient_at']) <= ANCHOR:
            receipts[path.stem] = proof
    roots = {proof['wallet'] for proof in receipts.values()}
    states = load_wallets(genesis/'wallet-history', master['digest'])
    linked, _, _, _ = graph(states, roots)
    obs = Observations()
    for wallet in sorted(linked):
        state = states[wallet]
        require(state['complete'] and state['rows'], 'historical linked wallet chain incomplete')
        blocks = [row['mc_seqno'] for row in state['rows']]
        require(min(blocks) > 0 and blocks == sorted(blocks), 'historical wallet block order differs')
        obs.ingest((wallet, row) for row in state['rows'])
    base = read(store/'continuation'/'v1'/'master'/'base.json')
    master_tip = base_state(base, master)['prefix']['rows'][-1]
    journal = build(obs, roots, emissions, receipts, ANCHOR)
    return master['digest'], master_tip, states, obs, journal


def current_plan(seqno, boundary, historical):
    master_digest, master_tip, states, obs, journal = historical
    require(master_tip['mc_seqno'] <= seqno and master_tip['time'] <= boundary['time'],
            'block predates the independently observed master tip')
    rows = {tx:row for tx, (_, row) in obs.rows.items()}
    require(all(row['time'] <= boundary['time'] for row in rows.values() if row['mc_seqno'] <= seqno),
            'wallet transaction timestamp exceeds master block')
    wallet_tips = {}
    for wallet in journal['wallet_net_raw']:
        eligible = [r for r in states[wallet]['rows'] if r['mc_seqno'] <= seqno]
        if eligible:
            wallet_tips[wallet] = eligible[-1]
    posting = journal_at_block(journal['journal'], wallet_tips,
                               {tx:row['mc_seqno'] for tx, row in rows.items()}, seqno)
    plan = signed({'version':1, 'boundary':boundary, 'master_digest':master_digest,
                   'master_tip':master_tip, 'wallet_tips':wallet_tips, **posting,
                   'historical_wallets':len(journal['wallet_net_raw']),
                   'unresolved_observations':journal['unresolved_counts']})
    return plan


def store_plan(folder, plan):
    path = folder/'plan.json'
    if path.exists():
        require(checked(read(path)) == plan, 'balance plan changed at fixed boundary')
    else:
        publish(plan, path)


def verdict(raw, boundary, wallet, row, expected):
    try:
        data = inspect_account(raw, boundary, wallet, row)
        amount = data['supply_raw'] if wallet == TOKEN else data['balance_raw']
        return {'status':'equal' if amount == expected else 'amount_differs',
                'expected_raw':expected, 'observed_raw':amount, 'account':data}
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        return {'status':'state_unresolved', 'reason':str(error)[:180]}


def load_wallet_observations(folder, plan, targets):
    current = {}
    directory = folder/'observations'
    if not directory.exists():
        return current
    for wallet_dir in sorted(directory.iterdir()):
        wallet = wallet_dir.name.replace('_', ':', 1)
        require(wallet in targets and wallet_dir.is_dir() and wallet_dir.name == key(wallet),
                'boundary observation outside plan')
        previous = None
        paths = sorted(wallet_dir.iterdir())
        require(bool(paths), 'empty boundary observation directory')
        for sequence, path in enumerate(paths):
            record = checked(read(path))
            require(path.name == f"state-{sequence:08d}.json" and
                    record['version'] == 1 and record['account'] == wallet and record['sequence'] == sequence
                    and record['previous_digest'] == (previous['digest'] if previous else None)
                    and record['plan_digest'] == plan['digest'], 'boundary observation lineage mismatch')
            previous = record
        current[wallet] = previous
    return current


def capture_states(folder, plan, fetch, limit, deadline):
    boundary = plan['boundary']
    targets = {**plan['wallet_tips'], TOKEN:plan['master_tip']}
    expected = {**plan['wallet_balances'], TOKEN:plan['master_distributions_raw']}
    results = load_wallet_observations(folder, plan, targets)
    outcomes = {w:verdict(rec['raw'], boundary, w, targets[w], expected[w]) for w, rec in results.items()}
    pending_path = folder/'pending.json'
    pending = checked(read(pending_path)) if pending_path.exists() else {'plan_digest':plan['digest'], 'failures':{}}
    require(pending['plan_digest'] == plan['digest'] and set(pending['failures']) <= set(targets),
            'boundary retry checkpoint differs')
    failures = dict(pending['failures'])
    now = int(time.time())
    queue = sorted(
        (wallet for wallet in targets
         if outcomes.get(wallet, {}).get('status') not in ('equal', 'amount_differs')
         and now - max(failures.get(wallet, {}).get('at', 0),
                       results.get(wallet, {}).get('observed_at', 0)) >= QUEUE_RETRY_SECONDS),
        key=lambda wallet: (wallet != TOKEN, wallet in results or wallet in failures,
                            failures.get(wallet, {}).get('at', 0), wallet)
    )
    attempted = added = 0
    stop = None
    def save_retry_queue():
        publish(signed({'plan_digest':plan['digest'], 'failures':failures}), pending_path)

    for wallet in queue[:limit]:
        if time.monotonic() >= deadline:
            stop = 'budget'
            break
        attempted += 1
        try:
            raw = fetch('liteserver/get_account_state/' + wallet, {'target_block':block_parameter(boundary)})
        except (OSError, ValueError) as error:
            failures[wallet] = {'at':int(time.time()), 'reason':type(error).__name__ + ': ' + str(error)[:180]}
            save_retry_queue()
            if isinstance(error, OSError) and getattr(error, 'code', None) != 404:
                stop = type(error).__name__
                break
            continue
        previous = results.get(wallet)
        sequence = previous['sequence'] + 1 if previous else 0
        record = signed({'version':1, 'sequence':sequence, 'account':wallet, 'plan_digest':plan['digest'],
                         'previous_digest':previous['digest'] if previous else None,
                         'observed_at':int(time.time()), 'raw':raw})
        path = folder/'observations'/key(wallet)/f"state-{sequence:08d}.json"
        require(not path.exists(), 'boundary state record already exists')
        path.parent.mkdir(parents=True, exist_ok=True)
        publish(record, path)
        results[wallet] = record
        outcomes[wallet] = verdict(raw, boundary, wallet, targets[wallet], expected[wallet])
        failures.pop(wallet, None)
        added += 1
    if limit:
        save_retry_queue()
    require(load_wallet_observations(folder, plan, targets) == results, 'boundary evidence cold replay differs')
    return outcomes, results, attempted, added, len(failures), stop


def run(store, evidence, center=request, alternate=tonapi_request, *, limit=DEFAULT_WORK, seconds=55):
    require(0 <= limit <= MAX_WORK and 0 < seconds <= 160, 'invalid balance acquisition budget')
    saved_history = history(store)
    obs = saved_history[3]
    seqno = max(row['mc_seqno'] for _, row in obs.rows.values())
    folder = evidence / str(seqno)
    start = time.monotonic()
    deadline = start + seconds
    if center is request:
        center = partial(center, deadline=deadline)
    if alternate is tonapi_request:
        alternate = partial(alternate, deadline=deadline)
    boundary, block_digest = load_boundary(folder, seqno, center, alternate, capture=bool(limit))
    plan = current_plan(seqno, boundary, saved_history)
    store_plan(folder, plan)
    outcomes, records, attempted, added, pending, stop = capture_states(folder, plan, alternate, limit, deadline)
    wallets = {w:o for w, o in outcomes.items() if w != TOKEN}
    counts = Counter(o['status'] for o in wallets.values())
    compared = [o for o in wallets.values() if o['status'] in ('equal', 'amount_differs')]
    summary = signed({
        'version':1, 'boundary':boundary, 'block_digest':block_digest, 'plan_digest':plan['digest'],
        'historical_wallets':plan['historical_wallets'], 'in_scope_wallets':len(plan['wallet_tips']),
        'historical_journal_digest':digest(saved_history[4]['journal']),
        'observed_wallets':len(wallets), 'compared_wallets':len(compared), 'wallet_verdicts':dict(counts),
        'observed_zero_balances':sum(o['observed_raw'] == '0' for o in compared),
        'observed_wallet_sum_raw':str(sum(integer(o['observed_raw']) for o in compared)),
        'journal_wallet_sum_raw':str(sum(signed_delta(v) for v in plan['wallet_balances'].values())),
        'master':outcomes.get(TOKEN, {'status':'unobserved'}),
        'inflight_raw':plan['inflight_raw'], 'inflight_messages':plan['inflight_messages'],
        'unresolved_journal_observations':plan['unresolved_observations'],
        'attempted':attempted, 'new_observations':added, 'pending_transport_failures':pending,
        'stop_reason':stop, 'elapsed_seconds':round(time.monotonic() - start, 3),
        'observation_heads_digest':digest({w:r['digest'] for w, r in records.items()}),
        'scope':'historical state BOCs matched to compared chain tips at one provider-corroborated block; Merkle membership and global completeness unverified',
    })
    publish(summary, folder/'status.json')
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--evidence', type=Path, required=True)
    parser.add_argument('--limit', type=int, default=DEFAULT_WORK)
    parser.add_argument('--seconds', type=int, default=55)
    args = parser.parse_args()
    status = run(args.store, args.evidence, limit=args.limit, seconds=args.seconds)
    print(json.dumps(status, sort_keys=True), flush=True)
