"""Bind historical balances, account membership and finality at one master block."""
import argparse
import json
from pathlib import Path

from continuation_shadow import require
from genesis_checkpoint import checked, signed
from indexer import integer, publish
from recovery import read


def reconcile(balances, merkle, finality):
    for field in ('boundary', 'block_digest'):
        require(balances[field] == merkle[field] == finality[field], f'boundary report mismatch: {field}')
    for field in ('plan_digest', 'observation_heads_digest'):
        require(balances[field] == merkle[field], f'boundary report mismatch: {field}')
    require(finality['forward_links'] > 0, 'missing signed masterchain link')

    total = balances['in_scope_wallets']
    observed = balances['observed_wallets']
    verified = merkle['verified_wallets']
    equal = balances['wallet_verdicts'].get('equal', 0)
    require(0 <= equal <= balances['compared_wallets'] <= observed <= total and 0 <= verified <= observed,
            'inconsistent wallet coverage')
    master = balances['master']
    master_verified = master['status'] == 'equal' and merkle['master_proof_verified'] is True
    observed_sum = integer(balances['observed_wallet_sum_raw'])
    journal_sum = integer(balances['journal_wallet_sum_raw'])
    in_flight = integer(balances['inflight_raw'])
    supply = integer(master['observed_raw']) if master_verified else None
    require(all(x >= 0 for x in (observed_sum, journal_sum, in_flight)), 'negative boundary summary amount')

    discrepancy = (equal != observed or verified != observed or merkle['failures'] or
                   master['status'] not in ('equal', 'unobserved') or
                   (master_verified and observed_sum+in_flight > supply))
    complete = total == observed and master_verified
    if complete and (observed_sum != journal_sum or observed_sum+in_flight != supply):
        discrepancy = True
    status = 'discrepancy' if discrepancy else 'reconciled' if complete else 'pending'
    return signed({
        'version':1, 'boundary':balances['boundary'], 'block_digest':balances['block_digest'],
        'plan_digest':balances['plan_digest'], 'observation_heads_digest':balances['observation_heads_digest'],
        'merkle_status_digest':merkle['digest'],
        'finality_status_digest':finality['digest'], 'historical_journal_digest':balances['historical_journal_digest'],
        'cohort_status':status, 'in_scope_wallets':total, 'observed_wallets':observed,
        'proved_wallets':verified, 'equal_wallets':equal, 'observed_zero_balances':balances['observed_zero_balances'],
        'verified_master_supply_raw':str(supply) if supply is not None else None,
        'observed_wallet_sum_raw':str(observed_sum), 'inflight_raw':str(in_flight),
        'inflight_messages':balances['inflight_messages'],
        'unresolved_journal_observations':balances['unresolved_journal_observations'],
        'scope':'known historical wallet cohort at one master block with provider-corroborated key checkpoint',
    })


def report(folder):
    records = [checked(read(folder/name)) for name in ('status.json','merkle-status.json','finality-status.json')]
    require(all(record['version'] == 1 for record in records), 'unsupported boundary report version')
    result = reconcile(*records)
    publish(result,folder/'reconciliation-status.json')
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    print(json.dumps(report(parser.parse_args().directory),sort_keys=True))
