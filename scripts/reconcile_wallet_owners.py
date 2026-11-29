"""Compare each wallet's initial owner with its owner at the verified historical block."""
import argparse
import json
from pathlib import Path

from balance_boundary import history
from boundary_account_state import WALLET_CODE, inspect_account
from continuation_shadow import require
from genesis_checkpoint import ANCHOR, checked, signed, validate_master, validate_receipt
from indexer import TOKEN, digest, integer
from recovery import read
from wallet_deployment import validate_saved
from wallet_stateinit import inspect_record


def initial_owners(genesis, states, master_digest, activation_archive, verified):
    master = read(genesis/'master.json')
    require(master['digest'] == master_digest == verified['master_digest'], 'initial owner master digest differs')
    emissions = validate_master(master)
    owners = {}
    for file in sorted((genesis/'receipts').glob('*.json')):
        record = read(file)
        receipt = validate_receipt(record,emissions[file.stem],master_digest)
        if integer(receipt['recipient_at']) <= ANCHOR:
            proof = inspect_record(record,receipt)
            owner = proof['owner_candidate']
            require(proof['master_candidate'] == TOKEN and owner and
                    owners.setdefault(receipt['wallet'],owner) == owner, 'initial receipt owner differs')
    mint_count = len(owners)
    recovered = {}
    for file in sorted((genesis/'wallet-deployment'/'observations').glob('*.json')):
        record = checked(read(file))
        wallet = record['wallet']
        require(wallet not in owners and file.name == wallet.replace(':','_')+'.json', 'duplicate activation wallet')
        state = states[wallet]
        row = record['activation']
        outcome = validate_saved(record,wallet,row,state['tip_digest'],master_digest)
        if outcome == 'matched':
            owners[wallet] = record['initial']['owner_candidate']
            continue
        replay_file = activation_archive/file.name
        if not replay_file.exists():
            continue
        proof = checked(read(replay_file))
        require(proof['master_digest'] == master_digest and proof['evidence']['wallet'] == wallet and
                proof['evidence']['source_activation_digest'] == record['digest'], 'activation replay identity differs')
        replay = proof['replay']['states']
        require(len(replay) == 1 and replay[0]['tx'] == row['tx'] and replay[0]['state_after'] == row['state_after'] and
                replay[0]['code_after'] == WALLET_CODE and replay[0]['owner'], 'activation replay result differs')
        owners[wallet] = replay[0]['owner']
        recovered[wallet] = proof['digest']
    require(len(recovered) == verified['verified_wallets'] and digest(recovered) == verified['archive_heads_digest'],
            'activation inputs differ from cold replay')
    return owners, mint_count, len(recovered)


def run(store, boundary_archive, activation_archive, replay_report):
    master_digest, _, states, _, journal = history(store)
    verified = checked(read(replay_report))
    require(verified['version'] == 1 and verified['verified_states'] == verified['verified_wallets'],
            'activation cold replay summary differs')
    plan = checked(read(boundary_archive/'plan.json'))
    balance = checked(read(boundary_archive/'reconciliation-status.json'))
    require(balance['cohort_status'] == 'reconciled' and plan['master_digest'] == master_digest and
            balance['plan_digest'] == plan['digest'] and balance['boundary'] == plan['boundary'],
            'boundary report differs from historical plan')
    initial, mint_count, recovered = initial_owners(store/'genesis'/'v1',states,master_digest,activation_archive,verified)
    observed = {}
    heads = {}
    for wallet, tip in sorted({TOKEN:plan['master_tip'],**plan['wallet_tips']}.items()):
        directory = boundary_archive/'observations'/wallet.replace(':','_')
        versions = sorted(directory.glob('state-*.json'))
        require(versions, 'missing boundary observation')
        observation = checked(read(versions[-1]))
        require(observation['plan_digest'] == plan['digest'] and observation['account'] == wallet,
                'boundary observation identity differs')
        heads[wallet] = observation['digest']
        if wallet != TOKEN:
            observed[wallet] = inspect_account(observation['raw'],plan['boundary'],wallet,tip)['owner']
    require(digest(heads) == balance['observation_heads_digest'], 'boundary inputs differ from reconciled archive')
    require(set(initial) <= set(observed) == set(journal['wallet_net_raw']), 'owner and historical wallet cohorts differ')
    differences = {w:[initial[w],observed[w]] for w in sorted(initial) if initial[w] != observed[w]}
    return signed({'version':1, 'boundary':plan['boundary'], 'master_digest':master_digest,
                   'historical_balance_digest':balance['digest'], 'activation_replay_digest':verified['digest'],
                   'boundary_wallets':len(observed), 'mint_wallets':mint_count, 'activation_wallets':len(initial)-mint_count,
                   'recovered_activation_wallets':recovered, 'matched':len(initial)-len(differences),
                   'differences':differences, 'unresolved':sorted(set(observed)-set(initial)),
                   'initial_owners_digest':digest(initial), 'observed_owners_digest':digest(observed),
                   'scope':'wallet owner identity at deployment and historical boundary'})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', type=Path, required=True)
    parser.add_argument('--boundary', type=Path, required=True)
    parser.add_argument('--activations', type=Path, required=True)
    parser.add_argument('--replay-summary', type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(run(args.store,args.boundary,args.activations,args.replay_summary),sort_keys=True))
