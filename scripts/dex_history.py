"""Immutable finalized transaction observations fetched in Toncenter batches."""
import base64

from genesis_checkpoint import checked, signed
from indexer import hash_id, publish
from recovery import read

LIMIT = 64


def index_batch(raw, requested):
    result = {}
    for tx in raw['transactions']:
        identity = hash_id(tx['hash'])
        if identity not in requested or identity in result:
            raise ValueError('unrequested or repeated finalized transaction')
        result[identity] = tx
    return result


def archive_batch(folder, requested, raw, observed_at):
    rows = index_batch(raw, set(requested))
    if rows:
        record = signed({'provider': 'toncenter/v3/transactions', 'version': 1, 'requested': sorted(requested),
                         'observed_at': observed_at, 'raw': raw})
        dest = folder / 'contract-observations' / (record['digest'] + '.json')
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            checked(read(dest))
        else:
            publish(record, dest)
    return rows


def load_history(folder):
    latest = {}
    for path in (folder / 'contract-observations').glob('*.json'):
        record = checked(read(path))
        if record['digest'] != path.stem or record['version'] != 1 or record['provider'] != 'toncenter/v3/transactions':
            raise ValueError('contract observation filename or lineage mismatch')
        priority = (record['observed_at'], record['digest'])
        for identity, tx in index_batch(record['raw'], set(record['requested'])).items():
            if identity not in latest or priority > latest[identity][0]:
                latest[identity] = priority, tx
    return {identity: row for identity, (_, row) in latest.items()}


def request_hashes(request, ids):
    return request('transactions', {
        'hash': [base64.b64encode(bytes.fromhex(h)).decode('ascii') for h in ids],
        'limit': len(ids),
    })
