"""Bind signed-block transaction observations to exact saved delivery endpoints."""
import json
import subprocess
from pathlib import Path

from continuation_shadow import require
from counterpart_discovery import match_endpoints
from genesis_checkpoint import checked, signed
from indexer import hash_id, integer
from recovery import read
from wallet_history import row


VERIFIER = Path(__file__).with_name('verify_signed_block_transactions.cjs')


def records(proof, plan, locations, known, target):
    require(plan['target_timestamp'] == target and locations['source_digest'] == plan['digest'],
            'signed block evidence belongs to another frontier')
    tasks = {entry['counterpart_tx']: entry for entry in plan['counterparts']}
    require(len(tasks) == len(plan['counterparts']), 'repeated counterpart target')
    result = {}
    for group in proof['groups']:
        block = group['block']
        for observed in group['transactions']:
            tx = observed['tx']
            task = tasks[tx]
            wallet, lt = task['counterpart_wallet'], task['counterpart_lt']
            require(observed['wallet'] == wallet and observed['lt'] == lt and tx not in result,
                    'signed counterpart target identity differs')
            raw = locations['transactions'][tx]
            ref = raw['block_ref']
            require((ref['workchain'],ref['shard'],ref['seqno']) == (block['workchain'],block['shard'],block['seqno']) and
                    integer(raw['mc_block_seqno']) == group['master']['seqno'], 'signed counterpart block route differs')
            normalized = row(raw,wallet,False)
            proven = {key:observed[key] for key in normalized}
            proven['lt'] = integer(proven['lt'])
            proven['previous_lt'] = integer(proven['previous_lt'])
            require(normalized == proven, 'indexer row differs from signed counterpart transaction')
            normalized.update(mc_seqno=group['master']['seqno'],alternate_success=observed['alternate_success'])
            for phase in ('before','after'):
                code = raw[f'account_state_{phase}'].get('code_hash')
                normalized['code_'+phase] = hash_id(code) if code else None
            original_wallet, original = known[task['original_tx']]
            edge = {'wallet':original_wallet,'peer':wallet,'side':task['side'],'message':task['message'],
                    'amount_raw':task['amount_raw'],'transaction':original['tx'],'lt':str(original['lt']),'time':original['time']}
            match_endpoints(edge,original,normalized,target)
            result[tx] = signed({'block_evidence_digest':proof['digest'],'plan_digest':plan['digest'],
                                 'edge':edge,'counterpart':normalized})
    require(len(result) == proof['verified_transactions'], 'proved counterpart census differs')
    return {entry['digest']:entry for entry in result.values()}


def replay(anchor, archive, known, target):
    plan = checked(read(archive/'plan.json'))
    locations = checked(read(archive/'locations.json'))
    raw = subprocess.check_output(['node',str(VERIFIER),str(anchor),str(archive),'--proof-json'],text=True,timeout=120)
    proof = checked(json.loads(raw))
    return proof['digest'], records(proof,plan,locations,known,target)
