"""Resume the bounded predecessor-page and metadata work emitted by shadow replay."""
import argparse
import base64
import fcntl
import json
import subprocess
import time
from functools import partial
from pathlib import Path

from continuation_shadow import require
from genesis_checkpoint import checked, signed
from indexer import hash_id, integer, publish
from provider import LEGACY_BASE, address, request, toncenter_request, transactions_by_hash
from recovery import read
from signed_block_counterparts import VERIFIER


def verify_page(payload):
    subprocess.run(['node',str(VERIFIER),'--verify-page'],input=json.dumps(payload),text=True,check=True,timeout=12)


def capture(archive, seconds, *, center=request, legacy=toncenter_request, verify=verify_page,
            master_digest=None, cutoff=None):
    archive = archive.resolve()
    lock_path = archive.with_name(f'.{archive.name}-predecessors.lock')
    with lock_path.open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        return capture_locked(archive,seconds,center,legacy,verify,master_digest,cutoff)


def capture_locked(archive, seconds, center, legacy, verify, master_digest, cutoff):
    work_path = archive/'predecessor-work.json'
    if not work_path.exists():
        return None
    work = checked(read(work_path))
    require(work['version'] == 1,'unsupported predecessor work version')
    if master_digest is not None:
        require(work['master_digest'] == master_digest and work['target_timestamp'] <= cutoff,
                'predecessor work belongs to a different history')
    folder = archive/'predecessor-pages'
    folder.mkdir(exist_ok=True)
    locations = archive/'predecessor-locations.json'
    indexed = checked(read(locations))['transactions'] if locations.exists() else {}
    cached = set()
    for file in folder.glob('*.json'):
        saved = checked(read(file))
        require(saved['include_digest'] == work['include_digest'],'predecessor page archive identity differs')
        cached.add((saved['wallet'],saved['tip']['tx']))
    deadline = time.monotonic()+seconds
    created = fetched = 0
    errors = []
    metadata = sorted(set(work['metadata'])-indexed.keys())
    try:
        fetch = partial(center,deadline=deadline)
        for start in range(0,len(metadata),48):
            if time.monotonic() >= deadline:
                break
            batch = metadata[start:start+48]
            require(all(hash_id(tx) == tx for tx in batch),'invalid predecessor transaction hash')
            result = transactions_by_hash(fetch,batch)
            indexed.update(result)
            fetched += len(result)
            publish(signed({'source_digest':work['digest'],'transactions':indexed}),locations)
        for tip in work['pages']:
            if time.monotonic() >= deadline:
                break
            wallet, tx = address(tip['wallet']),hash_id(tip['tx'])
            lt = str(integer(tip['lt']))
            require(wallet == tip['wallet'] and tx == tip['tx'] and lt == tip['lt'] and lt != '0',
                    'invalid predecessor page request')
            if (wallet,tx) in cached:
                continue
            params = {'address':wallet,'lt':lt,'hash':base64.b64encode(bytes.fromhex(tx)).decode(),
                      'limit':40,'archival':'true'}
            reply = legacy(LEGACY_BASE,'getTransactions',params,deadline)
            transactions = reply.get('result')
            require(reply.get('ok') is True and isinstance(transactions,list) and 0 < len(transactions) <= 40,
                    'archival provider returned no valid predecessor page')
            page = {'wallet':wallet,'tip':tip,'transactions':[row['data'] for row in transactions]}
            verify(page)
            publish(signed({'include_digest':work['include_digest'],'work_digest':work['digest'],**page}),
                    folder/f"{wallet.replace(':','_')}-{tx}.json")
            cached.add((wallet,tx))
            created += 1
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as error:
        errors.append({'type':type(error).__name__,'detail':str(error)[:180]})
    summary = signed({'version':1,'work_digest':work['digest'],'new_pages':created,'new_indexed_transactions':fetched,
                      'remaining_pages':sum((tip['wallet'],tip['tx']) not in cached for tip in work['pages']),
                      'remaining_indexed_transactions':sum(tx not in indexed for tx in work['metadata']),'errors':errors})
    publish(summary,archive/'predecessor-capture-status.json')
    return summary


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive',type=Path,required=True)
    parser.add_argument('--seconds',type=int,default=35)
    args = parser.parse_args()
    if args.seconds <= 0:
        parser.error('--seconds must be positive')
    result = capture(args.archive,args.seconds)
    if result is not None:
        print(result)
