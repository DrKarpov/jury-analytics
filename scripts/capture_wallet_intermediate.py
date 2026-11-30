"""Capture a bounded shard-block prefix ending at a saved historical wallet transaction."""
import argparse
import base64
import json
import time
from functools import partial
from pathlib import Path
from urllib.parse import quote

from balance_boundary import block_boundary, history
from boundary_account_state import MASTER_SHARD, block_id, block_parameter
from continuation_shadow import require
from genesis_checkpoint import signed
from indexer import hash_id, integer
from provider import LEGACY_BASE, address, paired, request, tonapi_request, toncenter_request, transactions_by_hash
from recovery import read
from wallet_deployment import evidence_path, validate_saved
from wallet_stateinit import boc


def lookup_header(fetch, workchain, shard, seqno):
    identifier = quote(f'({workchain},{shard},{seqno})', safe='')
    result = fetch('blockchain/blocks/'+identifier, {})
    block = block_id(result)
    require((block['workchain'],block['shard'],block['seqno']) == (workchain,shard,seqno),
            'unexpected shard block header')
    return result


def previous_master_block(previous_master, center, alternate):
    primary, secondary = paired(
        lambda: center('blocks', {'workchain':-1, 'shard':MASTER_SHARD, 'seqno':previous_master, 'limit':2}),
        lambda: lookup_header(alternate,-1,MASTER_SHARD,previous_master),
    )
    block = block_boundary(primary, secondary)
    require(block['seqno'] == previous_master, 'unexpected predecessor master block')
    return block


def read_prestate(wallet, first, block, alternate):
    reply = alternate('liteserver/get_account_state/'+wallet, {'target_block':block_parameter(block)})
    require(block_id(reply['id']) == block_id(block), 'prestate returned from different master block')
    raw = bytes.fromhex(reply['state'])
    cells, root = boc(raw, allow_library_references=True)
    require(cells[root]['hash'].hex() == first['state_before'], 'previous master block does not contain exact prestate')
    return base64.b64encode(raw).decode('ascii')


def initial_account(wallet, first, previous_master, center, alternate):
    if first['before'] == 'nonexist' and first['previous_tx'] is None and first['previous_lt'] == 0:
        return None
    block = previous_master_block(previous_master,center,alternate)
    return read_prestate(wallet,first,block,alternate)


def config_at(fetch, seqno):
    config = fetch('getConfigAll', {'mode':0, 'seqno':seqno})
    require(config.get('ok') is True, 'historical configuration unavailable')
    return config['result']['config']['bytes']


def capture_saved_activation(record, wallet, row, tip_digest, master_digest, alternate, legacy):
    validate_saved(record,wallet,row,tip_digest,master_digest)
    return capture_initial_transaction(wallet,row,record['raw'],record['digest'],alternate,legacy)


def capture_initial_transaction(wallet, row, raw, source_digest, alternate, legacy):
    require(row['before'] == 'nonexist' and row['previous_tx'] is None and row['previous_lt'] == 0,
            'saved activation requires a preceding account state')
    ref = raw['center']['transactions'][0]['block_ref']
    identity = (ref['workchain'],ref['shard'],ref['seqno'])
    require(raw['alternate']['block'] == '('+','.join(map(str,identity))+')',
            'saved activation shard block differs between providers')
    original = base64.b64encode(bytes.fromhex(raw['alternate']['raw'])).decode('ascii')
    previous_master = row['mc_seqno']-1
    header, config = paired(lambda: lookup_header(alternate,*identity), lambda: config_at(legacy,previous_master))
    return signed({'version':1, 'wallet':wallet, 'target_tx':row['tx'], 'block':header,
                   'config_master_seqno':previous_master, 'config':config, 'initial_account_boc':None,
                   'transactions':[{'row':row, 'boc':original, 'shard_block':ref}],
                   'source_activation_digest':source_digest})


def capture(wallet, rows, target, center, alternate, legacy):
    pos = next((i for i,row in enumerate(rows) if row['tx'] == target), None)
    require(pos is not None, 'target transaction absent from compared wallet history')
    master_seqno = rows[pos]['mc_seqno']
    start = pos
    while start > 0 and rows[start-1]['mc_seqno'] == master_seqno:
        start -= 1
    window = rows[start:pos+1]
    require(len(window) <= 64, 'master interval prefix exceeds the bounded transaction batch')
    by_tx = transactions_by_hash(center,[row['tx'] for row in window])
    require(len(by_tx) == len(window), 'provider omitted compared transactions in the master interval')
    for row in window:
        observed = by_tx[row['tx']]
        require(address(observed['account']) == wallet and integer(observed['lt']) == row['lt'] and
                integer(observed['mc_block_seqno']) == master_seqno, 'primary transaction identity differs')
    ref = by_tx[target]['block_ref']
    first = len(window)-1
    while first > 0 and by_tx[window[first-1]['tx']]['block_ref'] == ref:
        first -= 1
    selected = window[first:]
    header = lookup_header(alternate,ref['workchain'],ref['shard'],ref['seqno'])
    previous_master = master_seqno-1
    prestate = initial_account(wallet,selected[0],previous_master,center,alternate)
    config = config_at(legacy,previous_master)
    raw = legacy('getTransactions', {'address':wallet, 'limit':len(selected), 'to_lt':0, 'lt':rows[pos]['lt'],
                                     'hash':by_tx[target]['hash'], 'archival':'true'})
    require(raw.get('ok') is True and len(raw['result']) == len(selected), 'raw shard transaction prefix incomplete')
    transactions = []
    for row,response in zip(selected,reversed(raw['result'])):
        identity = response['transaction_id']
        require(hash_id(identity['hash']) == row['tx'] and integer(identity['lt']) == row['lt'],
                'raw transaction response does not match saved predecessor order')
        transactions.append({'row':row, 'boc':response['data'], 'shard_block':ref})
    return signed({'version':1, 'wallet':wallet, 'target_tx':target, 'block':header, 'config_master_seqno':previous_master,
                   'config':config, 'initial_account_boc':prestate, 'transactions':transactions})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--wallet', required=True)
    parser.add_argument('--tx', required=True)
    args = parser.parse_args()
    wallet = address(args.wallet)
    master_digest, _, states, _, journal = history(args.store)
    require(wallet in journal['wallet_net_raw'], 'wallet is absent from the historical linked journal')
    deadline = time.monotonic()+65
    center = partial(request, deadline=deadline)
    alternate = partial(tonapi_request, deadline=deadline)
    legacy = partial(toncenter_request, LEGACY_BASE, deadline=deadline)
    target = hash_id(args.tx)
    state = states[wallet]
    saved = evidence_path(args.store/'genesis'/'v1'/'wallet-deployment'/'observations',wallet)
    first = state['rows'][0]
    if saved.exists() and first['tx'] == target and first['before'] == 'nonexist':
        evidence = capture_saved_activation(read(saved),wallet,first,state['tip_digest'],master_digest,alternate,legacy)
    else:
        evidence = capture(wallet,state['rows'],target,center,alternate,legacy)
    print(json.dumps(evidence,sort_keys=True))


if __name__ == '__main__':
    main()
