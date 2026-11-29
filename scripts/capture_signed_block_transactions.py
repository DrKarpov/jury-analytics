"""Collect resumable Toncenter block and signature evidence for counterpart hashes."""
import argparse
import fcntl
import json
import subprocess
import time
from collections import defaultdict
from functools import partial
from pathlib import Path
from urllib.error import HTTPError

from continuation_shadow import require
from genesis_checkpoint import checked, signed
from indexer import hash_id, integer, publish
from provider import LEGACY_BASE, address, request, toncenter_request, transactions_by_hash
from recovery import read


VERIFIER = Path(__file__).with_name('verify_signed_block_transactions.cjs')
MASTER_SHARD = '-9223372036854775808'


def routes(plan, archive, supplied, deadline):
    targets = {entry['counterpart_tx']: entry for entry in plan['counterparts']}
    require(targets and len(targets) == len(plan['counterparts']), 'duplicate or empty counterpart targets')
    path = archive/'locations.json'
    if path.exists():
        record = checked(read(path))
        require(record['source_digest'] == plan['digest'], 'archive belongs to another counterpart plan')
        rows = record['transactions']
    else:
        rows = {}
        for file in supplied:
            for row in read(file)['transactions']:
                identity = hash_id(row['hash'])
                if identity in targets:
                    require(identity not in rows or rows[identity] == row, 'conflicting saved transaction locations')
                    rows[identity] = row
        pending = sorted(targets.keys()-rows.keys())
        fetch = partial(request, deadline=deadline)
        for i in range(0,len(pending),48):
            rows.update(transactions_by_hash(fetch,pending[i:i+48]))
        require(rows.keys() == targets.keys(), 'some counterpart locations are unavailable')
        publish(signed({'source_digest':plan['digest'],'transactions':rows}),path)
    require(rows.keys() == targets.keys(), 'saved counterpart locations do not cover the plan')
    groups = defaultdict(list)
    for tx, entry in sorted(targets.items()):
        wallet, lt = entry['counterpart_wallet'], entry['counterpart_lt']
        row = rows[tx]
        require(hash_id(row['hash']) == tx and address(row['account']) == wallet and str(integer(row['lt'])) == lt and
                integer(row['now']) <= plan['target_timestamp'], 'counterpart location identity differs')
        ref = row['block_ref']
        wc, shard, seqno = integer(ref['workchain']), ref['shard'], integer(ref['seqno'])
        require(wc == 0 and len(shard) == 16 and f'{int(shard,16):016x}' == shard and seqno > 0,
                'unsupported counterpart shard route')
        groups[integer(row['mc_block_seqno']), wc, shard, seqno].append({'wallet':wallet,'lt':lt,'tx':tx})
    return sorted(groups.items(),key=lambda item:(-len(item[1]),item[0]))


def collect(plan, anchor, archive, supplied, seconds):
    deadline = time.monotonic()+seconds
    checkpoint = checked(read(anchor/'finality.json'))['key']['seqno']
    groups = routes(plan,archive,supplied,deadline)
    saved_plan = archive/'plan.json'
    if saved_plan.exists():
        require(checked(read(saved_plan)) == plan, 'saved counterpart plan differs')
    else:
        publish(plan,saved_plan)
    master_ready = {checkpoint}

    def saved(name, method, params):
        path = archive/f'{name}-{method}.json'
        if not path.exists():
            reply = toncenter_request(LEGACY_BASE,method,params,deadline)
            result = reply.get('result')
            require(reply.get('ok') is True and isinstance(result,dict), f'missing Toncenter {method} data')
            publish(result,path)
        return path

    def master_chain(seqno):
        needed = set()
        while seqno not in master_ready:
            require(checkpoint < seqno and seqno not in needed, 'key path misses the configured checkpoint')
            needed.add(seqno)
            boc = saved(seqno,'getBlock',{'workchain':-1,'shard':MASTER_SHARD,'seqno':seqno,'archival':'true'})
            saved(seqno,'getMasterchainBlockSignatures',{'seqno':seqno})
            header = json.loads(subprocess.check_output(['node',str(VERIFIER),'--master-header',str(boc)],text=True))
            require(header['seqno'] == seqno and header['previous_key'] < seqno, 'invalid previous key sequence')
            seqno = header['previous_key']
        master_ready.update(needed)

    failures = []
    for (master,wc,shard,seqno), targets in groups:
        label = f'{wc}-{shard}-{seqno}'
        route = {'master':master,'shard':label,'transactions':targets}
        marker = archive/f'{label}-route.json'
        if marker.exists():
            prior = read(marker)
            require({**prior,'transactions':sorted(prior['transactions'],key=lambda entry:entry['tx'])} == route,
                    'saved route differs from the counterpart plan')
            continue
        if time.monotonic() >= deadline:
            break
        tag = int(shard,16)
        params = {'workchain':wc,'shard':str(tag-(1<<64) if tag>=1<<63 else tag),'seqno':seqno}
        try:
            master_chain(master)
            saved(label,'getBlock',{**params,'archival':'true'})
            saved(label,'getShardBlockProof',{**params,'from_seqno':master})
        except (OSError,ValueError,KeyError,subprocess.CalledProcessError) as error:
            failures.append({'shard':label,'type':type(error).__name__,'detail':str(error)[:180]})
            if isinstance(error,OSError) and not (isinstance(error,HTTPError) and error.code in (404,500)):
                break
            continue
        publish(route,marker)
    expected = {f'{wc}-{shard}-{seqno}-route.json' for (_,wc,shard,seqno),_ in groups}
    markers = list(archive.glob('*-route.json'))
    require(all(file.name in expected for file in markers), 'foreign route in the block archive')
    collected = [read(file) for file in markers]
    publish(signed({'source_digest':plan['digest'],'target_blocks':len(groups),'collected_blocks':len(collected),
                    'target_transactions':len(plan['counterparts']),
                    'collected_transactions':sum(len(group['transactions']) for group in collected),
                    'errors':failures}),archive/'collection-status.json')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan',type=Path,required=True)
    parser.add_argument('--anchor',type=Path,required=True)
    parser.add_argument('--archive',type=Path,required=True)
    parser.add_argument('--transactions',type=Path,nargs='*',default=[],help='Saved Toncenter transaction batches')
    parser.add_argument('--seconds',type=int,default=180)
    args = parser.parse_args()
    if args.seconds <= 0:
        parser.error('--seconds must be positive')
    args.archive.mkdir(parents=True,exist_ok=True)
    with (args.archive/'.capture.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        collect(checked(read(args.plan)),args.anchor,args.archive,args.transactions,args.seconds)
