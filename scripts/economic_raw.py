"""Bounded shared acquisition and deterministic replay of raw economic traces."""
import time
from collections import Counter, defaultdict, deque
from functools import partial

from dex_history import LIMIT as CONTRACT_LIMIT, load_history as load_contract_history
from dex_settlement import MOON_JURY_POOLS, inspect_settlements
from direct_transfer_adapter import RULE, evaluate, unresolved
from economic_backfill import PLAN_LIMIT, plan_record
from economic_trace_store import ARCHIVE_VERSION, archive_capture, capture_path, replay
from genesis_checkpoint import ANCHOR, checked, signed
from indexer import digest, hash_id, publish
from provider import tonapi_request
from raw_trace import VerifiedTrace, bind_compared_endpoints, evidence, good, op
from recovery import read

ROUTE_RULE = 'raw_route_inputs_v1'
RETRY_SECONDS = 600
TERMINAL = {'supported', 'unsupported', 'route_inputs_available', 'awaiting_paired_deliveries'}


def candidates(records, history):
    direct = {}
    grouped = defaultdict(list)
    venues = defaultdict(set)
    if history is not None:
        for trace, rows in history.traces.items():
            if any(row['source'] in MOON_JURY_POOLS or row['destination'] in MOON_JURY_POOLS for row in rows):
                venues[trace].add('moon_clmm')
    for movement in records:
        if movement['status'] in ('no_indexed_endpoint', 'ambiguous_indexed_endpoint',
                                  'indexed_endpoint_conflict'):
            continue
        trace = movement['trace']
        indexed = next(idx for idx in history.traces[trace] if idx['tx'] == movement['index_tx'])
        grouped[trace].append((movement, indexed))
        claim = movement['claim'] or {}
        if claim.get('venue') in ('stonfi_v2','dedust_v2','moon_clmm'):
            venues[trace].add(claim['venue'])
        if claim.get('venue') == 'moon':
            venues[trace].add('moon_clmm')
        if (movement['status'] in ('bound_transfer_claim', 'delivery_bound_no_economic_claim') and
                len(history.traces[trace]) == 1 and indexed['tx'] == movement['sender_tx'] and
                all(c['kind'] == 'transfer' for c in history.events.get(trace, []))):
            direct[trace] = (movement, indexed)
    for trace in venues:
        direct.pop(trace,None)
    routes = {t: (sorted(grouped[t], key=lambda x: x[0]['movement_id']),
                  sorted(v,key=lambda name:(name!='moon_clmm',name)),
                  min(row['time'] for row in history.traces[t])) for t,v in venues.items()}
    return direct, routes


def inspect_routes(raw, trace, legs, observed, contract_history=None):
    """Expose exact JURY edges for protocol adapters without asserting a swap."""
    result = {'rule': ROUTE_RULE, 'trace': trace, 'economic_kind': 'unknown',
              'paired_deliveries': [], 'unresolved_deliveries': {}, 'graph_issue_counts': {}}
    try:
        graph = VerifiedTrace(raw, trace)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as ex:
        return {**result, 'status': 'unresolved', 'category': unresolved(ex)['category']}
    for movement, indexed in sorted(legs, key=lambda x: x[0]['movement_id']):
        mid = movement['movement_id']
        try:
            message = bind_compared_endpoints(graph, movement, observed)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as ex:
            result['unresolved_deliveries'][mid] = unresolved(ex)['category']
            continue
        result['paired_deliveries'].append({
            'message': mid, 'sender_tx': movement['sender_tx'], 'recipient_tx': movement['recipient_tx'],
            'amount_raw': indexed['amount_raw'], 'opcode': op(message),
        })
    issues = Counter()
    causal_edges = []
    for tx_id, children in sorted(graph.children.items()):
        try:
            graph.outputs(tx_id)
            for child, message in children:
                graph.outputs(child)
                causal_edges.append({
                    'sender_tx': tx_id, 'recipient_tx': child, 'message': hash_id(message['hash']),
                    'opcode': op(message), 'sender_succeeded': good(graph.txs[tx_id]),
                    'recipient_succeeded': good(graph.txs[child]), 'bounced': message.get('bounced'),
                })
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as ex:
            issues[unresolved(ex)['category']] += 1
    causal_edges.sort(key=lambda x: (x['sender_tx'], x['recipient_tx'], x['message']))
    complete = not issues and not result['unresolved_deliveries']
    result['settlement'] = inspect_settlements(graph, legs, observed, contract_history or {}) if complete and legs else None
    status = ('route_inputs_available' if legs else 'awaiting_paired_deliveries') if complete else 'partial_route_inputs'
    return {**result, 'status': status,
            'graph_issue_counts': dict(issues), 'causal_edges': causal_edges,
            'external_output_messages': [
                {'sender_tx': tx_id, 'message': msg}
                for tx_id, hashes in sorted(graph.external_outputs.items()) for msg in sorted(hashes)
            ]}


def select_queue(direct, routes, active, pending, verdicts, now):
    def eligible(trace):
        return (verdicts.get(trace) not in TERMINAL and
                now - max(active.get(trace, {}).get('observed_at', 0),
                          pending.get(trace, {}).get('at', 0)) >= RETRY_SECONDS)

    lanes = defaultdict(list)
    for trace, (m, idx) in direct.items():
        if eligible(trace):
            lanes['legacy_transfer' if m['claim'] else (
                'recent_unclassified' if idx['time'] > ANCHOR else 'historical_unclassified'
            )].append((idx['time'], trace))
    for trace, (_, venues, first_seen) in routes.items():
        if eligible(trace):
            lanes[venues[0]].append((first_seen,trace))
    queue = []
    order = ('moon_clmm','legacy_transfer','historical_unclassified','recent_unclassified','stonfi_v2','dedust_v2')
    fresh = [deque(sorted(pair for pair in lanes[lane] if pair[1] not in pending and pair[1] not in active))
             for lane in order]
    retry = deque(sorted(
        (max(active.get(trace, {}).get('observed_at', 0), pending.get(trace, {}).get('at', 0)), trace)
        for lane in lanes.values() for _, trace in lane if trace in pending or trace in active
    ))
    while any(fresh) or retry:
        for name,lane in zip(order,fresh,strict=True):
            slots = 3 if name=='moon_clmm' else 1
            queue.extend(lane.popleft()[1] for _ in range(min(slots,len(lane))))
        if retry:
            queue.append(retry.popleft()[1])
    return queue


def run(store, records, history, observed, fetch=tonapi_request, limit=6, seconds=22):
    evidence(0 <= limit <= 20 and 0 < seconds <= 60, 'provider_format', 'invalid raw acquisition budget')
    folder = store / 'continuation' / 'v1' / 'economic-raw' / 'v2'
    if limit:
        folder.mkdir(parents=True, exist_ok=True)
    direct, routes = candidates(records, history)
    traces = set(direct) | set(routes)
    evidence(not (set(direct) & set(routes)), 'contradictory', 'competing raw adapter candidate')
    active = replay(folder, traces)
    contract_history = load_contract_history(folder)

    def interpret(trace, raw):
        if trace in direct:
            movement, indexed = direct[trace]
            return evaluate(raw, trace, indexed, movement, observed)
        return inspect_routes(raw, trace, routes[trace][0], observed, contract_history)

    def verdict(outcome):
        return outcome['category'] if outcome['status'] == 'unresolved' else outcome['status']

    outcomes = {t: interpret(t, rec['raw']) for t, rec in active.items()}
    pending_path = folder / 'pending.json'
    checkpoint = checked(read(pending_path)) if pending_path.exists() else {'version': ARCHIVE_VERSION, 'failures': {}}
    evidence(checkpoint['version'] == ARCHIVE_VERSION, 'contradictory', 'raw pending version mismatch')
    pending = checkpoint['failures']
    pending = {t: f for t, f in pending.items() if t in traces}
    now = int(time.time())
    started = time.monotonic()
    deadline = started + seconds
    if fetch is tonapi_request:
        fetch = partial(fetch, deadline=deadline)
    queue = select_queue(direct, routes, active, pending,
                         {t: verdict(o) for t, o in outcomes.items()}, now)
    attempts = added = read_failures = response_bytes = 0
    stop = None
    for trace in queue[:limit]:
        if time.monotonic() >= deadline:
            stop = 'budget'
            break
        attempts += 1
        try:
            raw = fetch('traces/' + trace, {})
        except (OSError, ValueError) as ex:
            read_failures += 1
            pending[trace] = {'at': int(time.time()), 'reason': type(ex).__name__ + ': ' + str(ex)[:160]}
            if isinstance(ex, OSError) and getattr(ex, 'code', None) != 404:
                stop = type(ex).__name__
                break
            continue
        # Persist even unsupported, partial or malformed JSON responses before interpretation.
        capture, wrote = archive_capture(folder, trace, raw, int(time.time()), active.get(trace))
        response_bytes += capture_path(folder, trace, capture['revision']).stat().st_size
        added += wrote
        if wrote:
            active[trace] = capture
            outcomes[trace] = interpret(trace, raw)
        result = outcomes[trace]
        if verdict(result) in TERMINAL:
            pending.pop(trace, None)
        else:
            pending[trace] = {'at': int(time.time()), 'reason': result.get('reason', verdict(result))}
    acquisition_elapsed = time.monotonic() - started if limit else 0
    restored = replay(folder, traces)
    evidence(active == restored and outcomes == {t: interpret(t, r['raw']) for t, r in restored.items()},
             'contradictory', 'raw evidence cold replay differs')
    pending = {t: f for t, f in pending.items() if verdict(outcomes.get(t, {'status': 'pending'}))
               not in TERMINAL}
    if limit:
        publish(signed({'version': ARCHIVE_VERSION, 'failures': pending}), pending_path)

    direct_outcomes = {t: o for t, o in outcomes.items() if t in direct}
    route_outcomes = {t: {**o, 'venue_claims': routes[t][1]} for t, o in outcomes.items() if t in routes}
    settlements = [proof for t in sorted(route_outcomes)
                   for proof in (route_outcomes[t].get('settlement') or {}).get('proofs', [])]
    contract_candidates = set()
    for proof in settlements:
        for role, tx_id in proof['contracts'].items():
            if proof['historical_code'][role] != 'missing':
                continue
            if tx_id not in contract_history:
                contract_candidates.add(tx_id)
                continue
            tx = contract_history[tx_id]
            if not tx['account_state_before'].get('code_hash') and int(tx['prev_trans_lt']):
                predecessor = hash_id(tx['prev_trans_hash'])
                if predecessor not in contract_history:
                    contract_candidates.add(predecessor)
    if limit:
        batch_queue = select_queue(direct, routes, restored, pending,
                                   {t: verdict(o) for t, o in outcomes.items()}, now)
        backfill = plan_record(history.head, history.cutoff,
                               ((t, restored.get(t, {}).get('digest')) for t in batch_queue[:PLAN_LIMIT]),
                               sorted(contract_candidates)[:CONTRACT_LIMIT])
        publish(backfill, folder / 'backfill-plan.json')
    supported = sorted((o['proof'] for o in direct_outcomes.values() if o['status'] == 'supported'),
                       key=lambda x: x['movement_id'])
    evidence(len({x['movement_id'] for x in supported}) == len(supported),
             'contradictory', 'duplicate raw adapter movement')
    return {
        'rule': RULE, 'candidate_traces': len(direct),
        'legacy_transfer_candidates': sum(bool(m['claim']) for m, _ in direct.values()),
        'unclassified_candidates': sum(not m['claim'] for m, _ in direct.values()),
        'raw_supported_direct_transfer_shapes': len(supported),
        'previously_unclassified_supported': sum(not direct[x['trace']][0]['claim'] for x in supported),
        'raw_observation_counts': dict(Counter(verdict(o) for o in direct_outcomes.values())),
        'new_observations': added, 'attempted': attempts,
        'archived_observations': sum(1 for _ in (folder / 'observations').glob('*/*.json')),
        'pending_failures': len(pending), 'pending_or_unverified': len(direct) - len(supported),
        'failure_reasons': dict(Counter(x['reason'] for x in pending.values())),
        'evidence_head_digest': digest({t: r['digest'] for t, r in restored.items()}),
        'proof_digest': digest(supported), 'examples': supported[:6], 'stop_reason': stop,
        'cold_replay_equal': True,
        'acquisition': {'elapsed_seconds': round(acquisition_elapsed, 3), 'archive_response_bytes': response_bytes,
                        'transport_failures': read_failures},
        'route_inputs': {'rule': ROUTE_RULE, 'candidate_traces': len(routes),
                         'observed_traces': len(route_outcomes), 'available_traces': sum(
                             o['status'] == 'route_inputs_available' for o in route_outcomes.values()),
                         'status_counts': dict(Counter(verdict(o) for o in route_outcomes.values())),
                         'settlement_legs_by_protocol': dict(Counter(p['protocol'] for p in settlements)),
                         'settlement_legs_by_code_status': dict(Counter(p['historical_code_status'] for p in settlements)),
                         'requested_contract_rows_pending': len(contract_candidates),
                         'settlement_digest': digest(settlements),
                         'paired_deliveries': sum(len(o['paired_deliveries']) for o in route_outcomes.values()),
                         'result_digest': digest(route_outcomes), 'examples': [route_outcomes[t] for t in sorted(route_outcomes)[:2]]},
    }
