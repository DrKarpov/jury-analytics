"""Append-only TonAPI trace revisions used by live shadow and backfill."""
from genesis_checkpoint import checked, signed
from indexer import digest, hash_id, publish
from raw_trace import evidence
from recovery import read

ARCHIVE_VERSION = 2


def capture_path(folder, trace, revision):
    return folder / 'observations' / trace / f'capture-{revision:08d}.json'


def archive_capture(folder, trace, raw, observed_at, previous):
    evidence(hash_id(trace) == trace, 'provider_format', 'invalid archive trace id')
    raw_digest = digest(raw)
    if previous and previous['raw_digest'] == raw_digest:
        return previous, False
    revision = previous['revision'] + 1 if previous else 0
    record = signed({'version': ARCHIVE_VERSION, 'provider': 'tonapi/v2/traces', 'trace': trace,
                     'revision': revision, 'previous_digest': previous['digest'] if previous else None,
                     'observed_at': observed_at, 'raw_digest': raw_digest, 'raw': raw})
    path = capture_path(folder, trace, revision)
    evidence(not path.exists(), 'contradictory', 'raw observation revision already exists')
    path.parent.mkdir(parents=True, exist_ok=True)
    publish(record, path)
    return record, True


def replay(folder, traces):
    active = {}
    for trace_folder in sorted((folder / 'observations').glob('*')):
        trace = trace_folder.name
        if trace not in traces:
            continue
        previous = None
        for revision, path in enumerate(sorted(trace_folder.glob('*.json'))):
            record = checked(read(path))
            evidence(record['version'] == ARCHIVE_VERSION and record['provider'] == 'tonapi/v2/traces' and
                     record['trace'] == trace and record['revision'] == revision and
                     record['previous_digest'] == (previous['digest'] if previous else None) and
                     path == capture_path(folder, trace, revision) and record['raw_digest'] == digest(record['raw']),
                     'contradictory', 'raw observation filename or lineage mismatch')
            previous = record
        if previous is not None:
            active[trace] = previous
    return active


