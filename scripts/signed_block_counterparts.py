"""Bind signed-block transaction observations to exact saved delivery endpoints."""
import json
import subprocess
from pathlib import Path

from continuation_shadow import require
from counterpart_discovery import match_endpoints
from genesis_checkpoint import ANCHOR, checked, signed
from indexer import hash_id, integer
from recovery import read
from wallet_history import row


VERIFIER = Path(__file__).with_name('verify_signed_block_transactions.cjs')


def normalized_row(raw, observed):
    normalized = row(raw,observed['wallet'],False)
    proven = {key:observed[key] for key in normalized}
    proven['lt'] = integer(proven['lt'])
    proven['previous_lt'] = integer(proven['previous_lt'])
    require(normalized == proven, 'indexer row differs from signed counterpart transaction')
    normalized.update(mc_seqno=integer(raw['mc_block_seqno']),alternate_success=observed['alternate_success'])
    for phase in ('before','after'):
        code = raw[f'account_state_{phase}'].get('code_hash')
        normalized['code_'+phase] = hash_id(code) if code else None
    return normalized


def records(proof, plan, locations, known, target):
    require(plan['target_timestamp'] <= target and locations['source_digest'] == plan['digest'],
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
            normalized = normalized_row(raw,observed)
            original_wallet, original = known[task['original_tx']]
            edge = {'wallet':original_wallet,'peer':wallet,'side':task['side'],'message':task['message'],
                    'amount_raw':task['amount_raw'],'transaction':original['tx'],'lt':str(original['lt']),'time':original['time']}
            match_endpoints(edge,original,normalized,plan['target_timestamp'])
            result[tx] = signed({'block_evidence_digest':proof['digest'],'plan_digest':plan['digest'],
                                 'edge':edge,'counterpart':normalized})
    require(len(result) == proof['verified_transactions'], 'proved counterpart census differs')
    return {entry['digest']:entry for entry in result.values()}


def replay(anchor, archive, known, target):
    plan = checked(read(archive/'plan.json'))
    locations = checked(read(archive/'locations.json'))
    raw = subprocess.check_output(['node',str(VERIFIER),str(anchor),str(archive),'--replay-json'],text=True,timeout=120)
    verified = json.loads(raw)
    proof = checked(verified['inclusion'])
    return proof['digest'], records(proof,plan,locations,known,target), verified['pages'], locations['transactions']


def bridges(pages, indexed, known, wallets, target):
    successors = {}
    for page in pages:
        for observed in page['transactions']:
            wallet = observed['wallet']
            if wallet not in wallets or not ANCHOR < observed['time'] <= target:
                continue
            pointer = (wallet,observed['previous_tx'],observed['previous_lt'],observed['state_before'])
            prior = successors.setdefault(pointer,(observed,page['source_digest']))
            require(prior[0] == observed,'competing authenticated predecessor transactions')
    heads = {}
    for wallet, current in known.values():
        if wallet in wallets and (wallet not in heads or current['lt'] > heads[wallet]['lt']):
            heads[wallet] = current
    accepted, missing = [], []
    for wallet, head in sorted(heads.items()):
        pointer = (wallet,head['tx'],str(head['lt']),head['state_after'])
        time = head['time']
        while pointer in successors:
            observed, source = successors[pointer]
            require(observed['time'] >= time,'predecessor page reverses account time')
            tx = observed['tx']
            if tx in indexed:
                accepted.append(signed({'predecessor_page_digest':source,'edge':{'peer':wallet},
                                        'counterpart':normalized_row(indexed[tx],observed)}))
            else:
                missing.append(tx)
            pointer = (wallet,tx,observed['lt'],observed['state_after'])
            time = observed['time']
    return accepted, sorted(set(missing))


def pending_pages(block_records, pages, known, wallets):
    heads = {}
    for wallet, row in known.values():
        if wallet in wallets:
            heads[wallet] = max(row['lt'],heads.get(wallet,0))
    tips = {}
    for entry in block_records.values():
        wallet = entry['edge']['peer']
        row = entry['counterpart']
        if wallet in heads and row['lt'] > heads[wallet]:
            if wallet not in tips or row['lt'] > tips[wallet]['lt']:
                tips[wallet] = row
    observed = {row['tx']:row for page in pages for row in page['transactions']}
    requests = []
    for wallet, tip in sorted(tips.items()):
        tx, lt, state = tip['tx'],tip['lt'],tip['state_after']
        while lt > heads[wallet] and tx in observed:
            row = observed[tx]
            require(row['wallet'] == wallet and integer(row['lt']) == lt and row['state_after'] == state,
                    'predecessor work does not follow its authenticated chain')
            tx, lt, state = row['previous_tx'],integer(row['previous_lt']),row['state_before']
        if lt > heads[wallet]:
            requests.append({'wallet':wallet,'tx':tx,'lt':str(lt),'state_after':state})
    return requests
