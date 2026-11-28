"""Replay a conservative single-delivery TEP-74 transfer against canonical rows."""
from indexer import integer
from provider import address
from raw_trace import VerifiedTrace, TraceEvidenceError, account, body, evidence, good, op
from raw_trace import bind_compared_endpoints

RULE = 'direct_transfer_shape_v2'
NOTIFY = '0x7362d09c'
EXCESS = '0xd53276db'


def bind_delivery(graph, indexed, movement, observed):
    evidence(indexed['tx'] == movement['sender_tx'], 'unsupported', 'indexed endpoint is not the sender')
    bind_compared_endpoints(graph, movement, observed)
    root, destination, query = graph.bind(indexed)
    evidence(destination == movement['recipient_tx'], 'contradictory', 'indexed delivery destination differs')
    return root, query


def verify(graph, trace, indexed, movement, observed):
    sender, recipient = movement['sender_tx'], movement['recipient_tx']
    root, query = bind_delivery(graph, indexed, movement, observed)
    evidence(root == trace, 'unsupported', 'transfer is not initiated by the trace root')
    source, destination = address(indexed['source']), address(indexed['destination'])
    sw, dw = observed[sender][0], observed[recipient][0]
    evidence(len({source, destination, sw, dw}) == 4, 'unsupported', 'overlapping wallet roles')
    root_tx = graph.txs[root]
    evidence(account(root_tx) == source and good(root_tx) and
             (root_tx.get('in_msg') or {}).get('msg_type') == 'ext_in_msg',
             'unsupported', 'root is not a successful external owner request')
    graph.outputs(root)
    # Require the declared response address to agree across transfer request
    # and delivery bodies before accepting any excess payment.
    notice_count = excess_count = no_gas_count = 0
    roles = {(root, sender), (sender, recipient)}
    for tx_id, children in graph.children.items():
        for child_id, message in children:
            evidence(message.get('bounced') is False, 'unsupported', 'bounced transfer edge')
            if (tx_id, child_id) in roles:
                continue
            child = graph.txs[child_id]
            evidence(tx_id == recipient and not graph.children[child_id],
                     'unsupported', 'additional causal leg')
            graph.outputs(child_id)
            data = body(message)
            if op(message) == NOTIFY and account(child) == destination:
                evidence(integer(data['query_id']) == query and
                         integer(data['amount']) == integer(indexed['amount_raw']) and
                         address(data['sender']) == source,
                         'contradictory', 'transfer notification differs')
                phase = child.get('compute_phase') or {}
                no_gas = (child.get('aborted') is True and child.get('success') is False and
                          phase.get('skipped') is True and phase.get('skip_reason') == 'cskip_no_gas' and
                          message.get('bounce') is False)
                evidence(good(child) or no_gas, 'unsupported', 'notification outcome has effects or is unknown')
                notice_count += 1
                no_gas_count += no_gas
            elif op(message) == EXCESS:
                request = body(graph.parents[sender][1])
                delivery = body(graph.parents[recipient][1])
                response = address(request['response_destination'])
                evidence(response == address(delivery['response_address']) == account(child) and
                         integer(data['query_id']) == query and good(child),
                         'unsupported', 'excess payment does not match the declared response')
                excess_count += 1
            else:
                raise TraceEvidenceError('unsupported', 'additional or unsupported causal leg')
    evidence(not graph.external_outputs, 'unsupported', 'transfer also emitted external messages')
    evidence(notice_count <= 1 and excess_count <= 1, 'unsupported', 'duplicate auxiliary legs')
    return {'rule': RULE, 'kind': 'direct_transfer_shape_supported', 'trace': trace,
            'movement_id': movement['movement_id'], 'sender_tx': sender, 'recipient_tx': recipient,
            'source_owner_request': source, 'destination_owner_request': destination,
            'amount_raw': indexed['amount_raw'], 'query_id': str(query),
            'notification_count': notice_count, 'no_gas_notification_count': no_gas_count,
            'excess_count': excess_count,
            'scope': 'BOC-backed trace shape and compared delivery endpoints; historical owner continuity unproven'}


def unresolved(ex):
    category = ex.category if isinstance(ex, TraceEvidenceError) else 'provider_format'
    return {'status': 'unresolved', 'category': category, 'reason': str(ex)[:160]}


def evaluate(raw, trace, indexed, movement, observed):
    try:
        graph = VerifiedTrace(raw, trace)
        return {'status': 'supported', 'proof': verify(graph, trace, indexed, movement, observed)}
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as ex:
        return unresolved(ex)
