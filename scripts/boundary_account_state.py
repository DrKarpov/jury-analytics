"""Decode JURY account BOCs and bind them to independently compared chain tips.

The liteserver response is retained with its proof bytes. These checks do
not verify the Merkle path from an authenticated masterchain state.
"""
from continuation_shadow import require
from indexer import TOKEN, hash_id, integer
from ton_cell import CellSlice
from wallet_stateinit import boc, owner_prefix_matches

WALLET_CODE = '4b8b6932a0f8207b9e6c63a23418141cdb08cd95caec88007b0559d57b168835'
MASTER_CODE = 'c7a631ddd03d8fac7ffb4be008cdd4dc863fbedd958971f18c70a8cdaabdb6cf'
MASTER_SHARD = '8000000000000000'


def block_id(raw):
    shard = raw['shard'].lower()
    require(len(shard) == 16 and int(shard, 16) > 0, 'invalid shard identifier')
    workchain = raw['workchain'] if 'workchain' in raw else raw['workchain_id']
    require(type(workchain) is int and integer(raw['seqno']) > 0, 'invalid block identity')
    return {'workchain':workchain, 'shard':shard, 'seqno':integer(raw['seqno']),
            'root_hash':hash_id(raw['root_hash']), 'file_hash':hash_id(raw['file_hash'])}


def block_parameter(block):
    return '(' + ','.join(str(block[k]) for k in ('workchain','shard','seqno','root_hash','file_hash')) + ')'


def active_account(encoded):
    cells, root_index = boc(bytes.fromhex(encoded), allow_library_references=True)
    root = cells[root_index]
    state = CellSlice(cells, root)
    require(state.uint(1) == 1, 'empty account at boundary')
    account = state.address()
    require(account is not None, 'account address missing')
    state.uint(8 * state.uint(3))  # cells:VarUInteger 7
    state.uint(8 * state.uint(3))  # bits:VarUInteger 7
    extra = state.uint(3)
    require(extra in (0, 1), 'unsupported account storage extra')
    if extra == 1:
        state.uint(256)
    state.uint(32)  # last_paid
    if state.uint(1):
        state.coins()
    account_lt = state.uint(64)
    state.coins()  # Native TON balance.
    state.maybe_ref()  # Extra currencies.
    require(state.uint(1) == 1, 'account is not active at boundary')
    depth = state.uint(5) if state.uint(1) else 0
    if state.uint(1):
        state.uint(2)  # TickTock.
    require(state.uint(1) == 1 and state.refs, 'account code missing')
    code_hash = cells[state.refs[0]]['hash'].hex()
    state.ref()
    require(state.uint(1) == 1 and state.refs, 'account data missing')
    data_hash = cells[state.refs[0]]['hash'].hex()
    contents = state.ref()
    state.maybe_ref()  # Libraries, already included in the account hash.
    state.end()
    return {'account':account, 'account_lt':str(account_lt), 'fixed_prefix_length':depth,
            'state_hash':root['hash'].hex(), 'code_hash':code_hash, 'data_hash':data_hash}, contents


def shard_contains(block, wallet):
    wc, account = wallet.split(':', 1)
    shard = int(block['shard'], 16)
    mask = ((1 << 64) - 1) ^ ((shard & -shard) * 2 - 1)
    return int(wc) == block['workchain'] and int(account[:16], 16) & mask == shard & mask


def inspect_account(raw, boundary, wallet, tip):
    require(block_id(raw['id']) == block_id(boundary), 'liteserver returned a different master block')
    shard = block_id(raw['shardblk'])
    require(shard_contains(shard, wallet) and bool(raw['proof']) and
            (wallet.startswith('-1:') or bool(raw['shard_proof'])), 'missing or incompatible account proof envelope')
    if wallet.startswith('-1:'):
        require(shard == block_id(boundary), 'master account reported in a different block')
    state, contents = active_account(raw['state'])
    require(state['account'] == wallet, 'account StateInit address differs')
    require(tip['after'] == 'active' and 0 < tip['time'] <= boundary['time'] and
            0 < tip['mc_seqno'] <= boundary['seqno'] and
            integer(state['account_lt']) >= integer(tip['lt']), 'account tip outside block')
    require(state['state_hash'] == tip['state_after'], 'account state hash differs from replayed chain tip')
    require(tip.get('code_after') == state['code_hash'], 'account code differs from replayed chain tip')
    result = {**state, 'shard':shard, 'tx':tip['tx']}
    if wallet == TOKEN:
        require(state['code_hash'] == MASTER_CODE and state['fixed_prefix_length'] == 0,
                'unsupported JURY master version')
        supply = contents.coins()
        contents.address()  # Current administrator can be absent.
        require(len(contents.bits) == 2 and len(contents.refs) == 2, 'unsupported JURY master data')
        return {**result, 'supply_raw':str(supply)}

    return {**result, **wallet_data(wallet,state,contents)}


def wallet_data(wallet,state,contents):
    require(state['code_hash'] == WALLET_CODE and state['fixed_prefix_length'] in (0, 8),
            'unsupported JURY wallet version')
    balance, owner, master = contents.coins(), contents.address(), contents.address()
    require(master == TOKEN and owner and owner_prefix_matches(owner, wallet, state['fixed_prefix_length']),
            'JURY wallet owner or master differs')
    require(len(contents.bits) == 32 and not contents.refs, 'unsupported JURY wallet data')
    return {'balance_raw':str(balance), 'owner':owner, 'master':master}
