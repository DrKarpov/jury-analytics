"""Replay full prefixes pinned to independently compared live master receipts."""
import time
from collections import Counter, defaultdict
from functools import partial

from continuation_shadow import require
from genesis_checkpoint import checked, signed
from indexer import publish
from peer_prefix import capture, identity, load_prefixes, start
from provider import request, tonapi_request
from recovery import read
from wallet_history import key


def acquire(folder, receipts, known, master_digest, center=request, alternate=tonapi_request,
            *, limit=3, seconds=15):
    require(0 <= limit <= 8 and 0 < seconds <= 40, 'invalid master wallet prefix budget')
    by_digest = {proof['digest']: proof for proof in receipts}
    require(len(by_digest) == len(receipts), 'duplicate master wallet receipt proof')
    options = defaultdict(list)
    for proof in receipts:
        options[proof['edge']['peer']].append(proof)
    directory = folder / 'master-wallet-prefixes'
    states = load_prefixes(directory, by_digest, master_digest)
    previous_pages = sum(state['pages'] for state in states.values())
    pending = folder / 'master-wallet-prefix-pending.json'
    old = checked(read(pending)) if pending.exists() else {'master_digest':master_digest, 'failures':{}}
    require(old['master_digest'] == master_digest, 'master wallet retry identity mismatch')
    failures = {wallet: value for wallet, value in old['failures'].items() if wallet in options}
    now = int(time.time())
    jobs = sorted(
        (wallet for wallet in options
         if (wallet in states or wallet not in known) and not states.get(wallet, {}).get('complete')
         and now - failures.get(wallet, {}).get('at', 0) >= 600),
        key=lambda wallet: (wallet not in states, failures.get(wallet, {}).get('at', 0), wallet)
    )
    deadline = time.monotonic() + seconds
    if center is request:
        center = partial(center, deadline=deadline)
    if alternate is tonapi_request:
        alternate = partial(alternate, deadline=deadline)
    attempted = 0
    stop = None
    for wallet in jobs[:limit]:
        if time.monotonic() >= deadline:
            stop = 'budget'
            break
        attempted += 1
        if wallet in states:
            state = states[wallet]
            proof = by_digest[state['proof_digest']]
        else:
            proof = max(options[wallet], key=lambda value: (value['counterpart']['lt'], value['digest']))
            state = start(proof)
        try:
            record, advanced = capture(state, proof, master_digest, center, alternate)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
            failures[wallet] = {'at':int(time.time()), 'reason':str(error)[:180]}
            if isinstance(error, OSError) and getattr(error, 'code', None) != 404:
                stop = type(error).__name__
                break
            continue
        path = directory / key(wallet) / f"page-{state['pages']:08d}.json"
        require(not path.exists(), 'master wallet prefix page already exists')
        path.parent.mkdir(parents=True, exist_ok=True)
        publish(record, path)
        states[wallet] = advanced
        failures.pop(wallet, None)
    require(load_prefixes(directory, by_digest, master_digest) == states, 'master wallet prefix cold replay differs')
    bases = {}
    unresolved = Counter()
    for wallet, state in states.items():
        ident, reason = identity(state)
        if ident is not None:
            bases[wallet] = state
        else:
            unresolved[reason] += 1
    if options or pending.exists():
        publish(signed({'master_digest':master_digest, 'failures':failures}), pending)
    return bases, {
        'candidate_wallets':len(options), 'attempted':attempted, 'identified_prefixes':len(bases),
        'new_pages':sum(state['pages'] for state in states.values()) - previous_pages,
        'pending_failures':len(failures), 'unresolved_prefixes':dict(unresolved), 'stop_reason':stop,
    }
