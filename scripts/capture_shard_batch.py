"""Resume bounded prestate acquisition and replay for a saved full shard block."""
import argparse
import fcntl
import json
import subprocess
import sys
import time
from functools import partial
from pathlib import Path
from urllib.error import HTTPError

from balance_boundary import history
from boundary_account_state import block_parameter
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
    return interval_catalog(master_digest,master_seqno,context_digest,wallets)


def interval_catalog(master_digest, master_seqno, context_digest, wallets):
    return signed({'version':1, 'master_digest':master_digest, 'master_seqno':master_seqno,
                   'context_digest':context_digest,
                   'wallets':{wallet:sorted(rows,key=lambda row:row['lt']) for wallet,rows in wallets.items()
                              if any(row['after'] == 'active' and row['code_after'] is None for row in rows)}})


def node(mode, *paths, payload=None):
    result = subprocess.run(['node',str(NODE),mode,*map(str,paths)], check=True, stdout=subprocess.PIPE, text=True,
                            input=json.dumps(payload) if payload is not None else None,
                            stderr=subprocess.PIPE if payload is not None else None)
    return json.loads(result.stdout)


def capture(args, *, catalog=None, deadline=None):
    context = checked(read(args.context))
    master = checked(read(args.master_archive/'block.json'))['boundary']['seqno']
    prior = master-1
    archive = args.archive
    catalog_file = archive/'catalog.json'
    if catalog is None:
        catalog = catalog_for(args.store,master,context['digest'])
    require(catalog['master_seqno'] == master and catalog['context_digest'] == context['digest'],
            'batch catalog does not match the requested block context')
    if catalog_file.exists():
        require(checked(read(catalog_file)) == catalog, 'saved batch catalog differs from source history')
    else:
        publish(catalog,catalog_file)
    plan = node('plan',args.boc,args.context,catalog_file)
    state_file = archive/'prestates.json'
    prestates = {}
    shard_prestates = {}
    if state_file.exists():
        saved = checked(read(state_file))
        require(saved['version'] == 1 and saved['catalog_digest'] == catalog['digest'],
                'saved batch prestates differ from catalog')
        prestates = saved['wallets']
        shard_prestates = saved.get('shard_wallets',{})
    predecessor = plan['predecessor']

    def save_prestates():
        record = {'version':1,'catalog_digest':catalog['digest'],'wallets':prestates}
        if shard_prestates:
            record['shard_wallets'] = shard_prestates
        publish(signed(record),state_file)

    if deadline is None:
        deadline = time.monotonic()+args.seconds
    center = partial(request,deadline=deadline)
    alternate = partial(tonapi_request,deadline=deadline)
    block = None
    attempts = 0
    for entry in plan['wallets']:
        first = entry['rows'][0]
        wallet = entry['wallet']
        if (wallet in prestates or wallet in shard_prestates or
            (first['before'] == 'nonexist' and first['previous_tx'] is None and first['previous_lt'] == 0)):
            continue
        if attempts >= args.limit or time.monotonic() >= deadline:
            break
        attempts += 1
        try:
            if predecessor is not None:
                try:
                    reply = alternate('liteserver/get_account_state/'+wallet,{'target_block':block_parameter(predecessor)})
                    node('prestate',payload={'response':reply,'predecessor':predecessor,'wallet':wallet,
                                             'first':first,'time':context['block']['gen_utime']})
                except HTTPError as exc:
                    if exc.code not in (400,404,422):
                        raise
                    print(f'Exact shard prestate unavailable for {wallet}: HTTP {exc.code}',file=sys.stderr)
                except subprocess.CalledProcessError as exc:
                    detail = (exc.stderr or 'invalid account proof').splitlines()[0]
                    print(f'Exact shard prestate rejected for {wallet}: {detail}',file=sys.stderr)
                else:
                    shard_prestates[wallet] = reply
                    save_prestates()
                    continue
            if block is None:
                block = previous_master_block(prior,center,alternate)
            prestates[wallet] = read_prestate(wallet,first,block,alternate)
        except OSError as exc:
            print(f'Prestate request stopped at {wallet}: {exc}',file=sys.stderr)
            break
        except ValueError as exc:
            print(f'Unresolved prestate for {wallet}: {exc}',file=sys.stderr)
        else:
            save_prestates()
    if not state_file.exists():
        save_prestates()
    report = node('replay',args.boc,args.context,catalog_file,state_file,args.master_archive,args.shard_proof)
    publish(report,archive/'report.json')
    return report


def locked_capture(args, **options):
    args.archive.mkdir(parents=True,exist_ok=True)
    with (args.archive/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        return capture(args,**options)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('store','boc','context','master-archive','shard-proof','archive'):
        parser.add_argument('--'+flag, type=Path, required=True)
    parser.add_argument('--limit',type=int,default=30,help='Maximum wallets to query. Use zero for a cold replay.')
    parser.add_argument('--seconds',type=int,default=90,help='Wall-time budget for prestate acquisition.')
    args = parser.parse_args()
    if not 0 <= args.limit <= 64 or args.seconds <= 0:
        parser.error('limit must be 0–64 and seconds must be positive')
    result = locked_capture(args)
    print(json.dumps({key:result[key] for key in ('master_seqno','shard_seqno','recovered','unresolved','outside_block','digest')}))
