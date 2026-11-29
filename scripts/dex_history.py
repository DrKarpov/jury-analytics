"""Immutable finalized transaction observations fetched in Toncenter batches."""
from genesis_checkpoint import checked, signed
from indexer import publish
from provider import index_transaction_batch
from recovery import read

LIMIT = 64


def archive_batch(folder, requested, raw, observed_at):
    rows = index_transaction_batch(raw, set(requested))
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
        for identity, tx in index_transaction_batch(record['raw'], set(record['requested'])).items():
            if identity not in latest or priority > latest[identity][0]:
                latest[identity] = priority, tx
    return {identity: row for identity, (_, row) in latest.items()}
