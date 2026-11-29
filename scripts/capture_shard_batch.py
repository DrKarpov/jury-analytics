"""Resume bounded prestate acquisition and replay for a saved full shard block."""
import argparse
import fcntl
import json
import subprocess
import sys
import time
from functools import partial
from pathlib import Path

from balance_boundary import history
from capture_wallet_intermediate import previous_master_block, read_prestate
from continuation_shadow import require
from genesis_checkpoint import checked, signed
from indexer import publish
from provider import request, tonapi_request
from recovery import read


NODE = Path(__file__).with_name('replay_shard_batch.cjs')


def catalog_for(store, master_seqno, context_digest):
    master_digest, _, _, observations, _ = history(store)
    wallets = {}
    for wallet,row in observations.rows.values():
        if row['mc_seqno'] == master_seqno:
            wallets.setdefault(wallet,[]).append(row)
    return signed({'version':1, 'master_digest':master_digest, 'master_seqno':master_seqno,
                   'context_digest':context_digest,
                   'wallets':{wallet:sorted(rows,key=lambda row:row['lt']) for wallet,rows in wallets.items()
                              if any(row['after'] == 'active' and row['code_after'] is None for row in rows)}})


def node(mode, *paths):
    result = subprocess.run(['node',str(NODE),mode,*map(str,paths)], check=True, stdout=subprocess.PIPE, text=True)
    return json.loads(result.stdout)


def capture(args):
    context = checked(read(args.context))
    master = checked(read(args.master_archive/'block.json'))['boundary']['seqno']
    prior = master-1
    archive = args.archive
    catalog_file = archive/'catalog.json'
    catalog = catalog_for(args.store,master,context['digest'])
    if catalog_file.exists():
        require(checked(read(catalog_file)) == catalog, 'saved batch catalog differs from source history')
    else:
        publish(catalog,catalog_file)
    plan = node('plan',args.boc,args.context,catalog_file)
    state_file = archive/'prestates.json'
    prestates = {}
    if state_file.exists():
        saved = checked(read(state_file))
        require(saved['version'] == 1 and saved['catalog_digest'] == catalog['digest'],
                'saved batch prestates differ from catalog')
        prestates = saved['wallets']
    deadline = time.monotonic()+args.seconds
    center = partial(request,deadline=deadline)
    alternate = partial(tonapi_request,deadline=deadline)
    block = None
    attempts = 0
    for entry in plan['wallets']:
        first = entry['rows'][0]
        wallet = entry['wallet']
        if wallet in prestates or (first['before'] == 'nonexist' and first['previous_tx'] is None and first['previous_lt'] == 0):
            continue
        if attempts >= args.limit or time.monotonic() >= deadline:
            break
        attempts += 1
        try:
            if block is None:
                block = previous_master_block(prior,center,alternate)
            prestates[wallet] = read_prestate(wallet,first,block,alternate)
        except OSError as exc:
            print(f'Prestate request stopped at {wallet}: {exc}',file=sys.stderr)
            break
        except ValueError as exc:
            print(f'Unresolved prestate for {wallet}: {exc}',file=sys.stderr)
        else:
            publish(signed({'version':1,'catalog_digest':catalog['digest'],'wallets':prestates}),state_file)
    if not state_file.exists():
        publish(signed({'version':1,'catalog_digest':catalog['digest'],'wallets':prestates}),state_file)
    report = node('replay',args.boc,args.context,catalog_file,state_file,args.master_archive,args.shard_proof)
    publish(report,archive/'report.json')
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('store','boc','context','master-archive','shard-proof','archive'):
        parser.add_argument('--'+flag, type=Path, required=True)
    parser.add_argument('--limit',type=int,default=30,help='Maximum prestate requests. Use zero for a cold replay.')
    parser.add_argument('--seconds',type=int,default=90,help='Wall-time budget for prestate acquisition.')
    args = parser.parse_args()
    if not 0 <= args.limit <= 64 or args.seconds <= 0:
        parser.error('limit must be 0–64 and seconds must be positive')
    args.archive.mkdir(parents=True,exist_ok=True)
    with (args.archive/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        result = capture(args)
    print(json.dumps({key:result[key] for key in ('master_seqno','shard_seqno','recovered','unresolved','outside_block','digest')}))
