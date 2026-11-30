"""Recover missing activation code using the exact saved account state hash."""
import base64
import json
import subprocess
import time
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from boundary_account_state import WALLET_CODE, active_account, wallet_data
from capture_wallet_intermediate import capture_initial_transaction
from genesis_checkpoint import checked, signed
from indexer import integer, publish
from provider import BUDGET_EXHAUSTED, LEGACY_BASE, tonapi_request, toncenter_request
from recovery import read
from wallet_stateinit import inspect_record, require


REPLAY = Path(__file__).with_name('replay_wallet_intermediate.cjs')


def stateinit(wallet, activation, code):
    row = activation['row']
    proof = {'wallet':wallet, 'message':row['in']['hash'], 'recipient_tx':row['tx']}
    return inspect_record({'raw':activation['raw']},proof,historical_code=code)


def verify(record,wallet,activation,master_digest):
    checked(record)
    row = activation['row']
    require(record['version']==1 and record['wallet']==wallet and record['master_digest']==master_digest and
            record['activation_tx']==row['tx'] and record['activation_page_digest']==activation['page_digest'] and
            row['after']=='active' and row.get('code_after') is None,'peer activation checkpoint identity mismatch')
    state,contents = active_account(base64.b64decode(record['state_boc'],validate=True).hex())
    require(state['account']==wallet and state['state_hash']==row['state_after'] and
            integer(state['account_lt'])>=row['lt'],'peer activation account state hash differs')
    wallet_identity = wallet_data(wallet,state,contents)
    initial = stateinit(wallet,activation,state['code_hash'])
    require(initial['owner_candidate']==wallet_identity['owner'] and
            initial['fixed_prefix_length']==state['fixed_prefix_length'],'peer activation identity differs from StateInit')
    return initial


def activation_input(prefix):
    observations = prefix['activation_observations']
    if prefix['complete'] and len(observations)==1:
        return observations[0].get('replay_input')
    return None


def load(folder,prefixes,master_digest):
    result = {}
    for path in sorted(folder.glob('*.json')):
        record = read(path)
        wallet = record['wallet']
        activation = activation_input(prefixes[wallet]) if wallet in prefixes else None
        require(path.stem==wallet.replace(':','_') and activation is not None,'orphan peer activation state')
        result[wallet] = verify(record,wallet,activation,master_digest)
    return result


def recover(folder,prefixes,master_digest,seconds,weights,*,alternate=tonapi_request,legacy=toncenter_request):
    verified = load(folder,prefixes,master_digest)
    candidates = [(wallet,activation_input(prefix)) for wallet,prefix in prefixes.items() if wallet not in verified]
    candidates = sorted(((w,a) for w,a in candidates if a is not None),key=lambda item:(-weights.get(item[0],0),item[0]))
    deadline = time.monotonic()+seconds
    if alternate is tonapi_request:
        alternate = partial(alternate,deadline=deadline)
    legacy = partial(legacy,LEGACY_BASE,deadline=deadline)
    attempted = recovered = 0
    failures = {}
    for wallet,activation in candidates:
        if time.monotonic()>=deadline:
            break
        attempted += 1
        try:
            stateinit(wallet,activation,WALLET_CODE)
            row = activation['row']
            evidence = capture_initial_transaction(wallet,row,activation['raw'],activation['page_digest'],alternate,legacy)
            remaining = deadline-time.monotonic()
            if remaining<=0:
                break
            with TemporaryDirectory() as tmp:
                source = Path(tmp)/'activation.json'
                publish(evidence,source)
                result = json.loads(subprocess.check_output(['node',str(REPLAY),str(source)],text=True,timeout=min(remaining,15)))
            record = signed({'version':1,'wallet':wallet,'master_digest':master_digest,
                             'activation_page_digest':activation['page_digest'],'activation_tx':row['tx'],
                             'state_boc':result['states'][0]['account_boc']})
            initial = verify(record,wallet,activation,master_digest)
        except (OSError,ValueError,KeyError,TypeError,AttributeError,IndexError,subprocess.SubprocessError) as error:
            if time.monotonic()>=deadline or str(error)==BUDGET_EXHAUSTED:
                break
            failures[wallet] = type(error).__name__+': '+str(error)[:180]
            if isinstance(error,OSError) and getattr(error,'code',None)!=404:
                break
            continue
        folder.mkdir(exist_ok=True)
        path = folder/(wallet.replace(':','_')+'.json')
        require(not path.exists(),'peer activation checkpoint already exists')
        publish(record,path)
        verified[wallet] = initial
        recovered += 1
    require(load(folder,prefixes,master_digest)==verified,'peer activation archive replay differs')
    return verified,{'verified':len(verified),'attempted':attempted,'recovered':recovered,
                     'remaining':len(candidates)-recovered,'failures':failures}
