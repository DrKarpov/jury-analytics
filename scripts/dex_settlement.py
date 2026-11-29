"""BOC-backed native/JURY legs for documented STON.fi v2 and DeDust CPMM v2 paths.

Every proof refers to one delivered JURY movement and independently reports
the historical code evidence. Route-wide PnL, fee inference and unsupported
settlement shapes are outside these rules.
"""
from collections import Counter

from direct_transfer_adapter import unresolved
from indexer import hash_id, integer
from liquidity_proof import POOL_CODE
from provider import address
from raw_trace import account, bind_compared_endpoints, evidence, good, lt, op

STON_SWAP, STON_PAY, PTON = '0x6664de2a', '0x657b54f5', '0x01f3835d'
STON_SWAP_OK = 0xc64370e5
PAY_NATIVE, NOTIFY, DEDUST_PAYOUT = '0xa5a7cbf8', '0x7362d09c', '0x3216ca09'
DEDUST_EVENT, DEDUST_SWAP, PAY_JETTON = 0x78e79ba4, 0xc442500f, 0xcbc33949
TRANSFER = '0x0f8a7ea5'
FEE_NAMES = ('lp', 'creator', 'protocol', 'partner', 'referrer')
RULE = 'native_dex_settlement_v1'

# Exact historical code families observed with these documented ABI paths.
# Adding a family requires a new reviewed rule or additional pinned evidence.
CODE_FAMILIES = {
    'ston_pool': 'ec614ea4aaea3f7768606f1c1632b3374d3de096a1e7c4ba43c8009c487fee9d',
    'ston_router': 'a7e2f92c4bccbdbaaa0c083aa1da9762b52023134234adeb3b7bc8e72dbd1182',
    'ston_pton': 'ed91066ad36ee3aaaff29e78db287acb51376292ea0e01bca1b92c97cdf0421b',
    'dedust_cpmm': POOL_CODE,
}


def need(condition, reason):
    evidence(condition, 'unsupported', reason)


def exactly_one(values, reason):
    need(len(values) == 1, reason)
    return values[0]


def payload(graph, tx, opcode):
    detail, value = graph.message_body(tx)
    need(detail.uint(32) == int(opcode, 16), 'opcode differs from serialized payload')
    return detail, value


def transfer(graph, tx):
    data, _ = payload(graph, tx, TRANSFER)
    return data.uint(64), data.coins(), data.address()


def notification(graph, tx):
    data, _ = payload(graph, tx, NOTIFY)
    query, amount, owner = data.uint(64), data.coins(), data.address()
    return query, amount, owner, data.either()


def pton(graph, tx):
    data, attached = payload(graph, tx, PTON)
    query, amount = data.uint(64), data.coins()
    data.address()  # Refund destination is separate from the economic owner.
    return query, amount, attached, data.either()


def jury_leg(graph, legs, observed, *, sender=None, recipient=None, source, destination, amount):
    movement, indexed = exactly_one([
        (movement, indexed) for movement, indexed in legs
        if (sender is None or movement['sender_tx'] == sender) and
        (recipient is None or movement['recipient_tx'] == recipient) and
        (indexed['source'], indexed['destination'], integer(indexed['amount_raw'])) ==
        (source, destination, amount)
    ], 'missing or ambiguous independently paired JURY leg')
    bind_compared_endpoints(graph, movement, observed)
    return movement['movement_id']


def result(protocol, side, pool, owner, recipient, movement, jury, native, attached, **extra):
    return {'protocol': protocol, 'side': side, 'pool_tx': pool, 'owner': owner, 'recipient': recipient,
            'movement_id': movement, 'jury_amount_raw': str(jury), 'native_amount_raw': str(native),
            'attached_native_raw': str(attached), **extra}


def ston_swap(graph, pool, legs, observed):
    router_request, _ = graph.incoming(pool, STON_SWAP)
    router = account(graph.txs[router_request])
    swap, _ = payload(graph, pool, STON_SWAP)
    query, owner = swap.uint(64), swap.address()
    amounts_in = (swap.coins(), swap.coins())
    swap_request = swap.ref()
    request_identity = swap_request.identity()
    need(swap_request.uint(32) == int(STON_SWAP, 16), 'unsupported STON.fi request variant')
    target_wallet = swap_request.address()
    swap_request.address()  # refund
    swap_request.address()  # excesses
    swap_request.uint(64)  # deadline
    limits = swap_request.ref()
    minimum, receiver = limits.coins(), limits.address() or owner
    swap_request.end()
    swap.end()
    pay_tx, _ = graph.edge(pool, STON_PAY, router)
    pay, _ = payload(graph, pay_tx, STON_PAY)
    pay_query, to = pay.uint(64), pay.address()
    pay.address()  # excesses
    caller, status = pay.address(), pay.uint(32)
    pay.maybe_ref()  # custom payload may trigger a downstream leg
    payouts = pay.ref()
    payouts.coins()  # forwarding TON
    amount0, wallet0, amount1, wallet1 = payouts.coins(), payouts.address(), payouts.coins(), payouts.address()
    payouts.end()
    pay.end()
    need(pay_query == query and to == receiver and caller == owner and status == STON_SWAP_OK,
         'STON.fi callback is a refund, failure, or unrelated payout')
    out_slot, out_amount, out_wallet = exactly_one([
        (slot, amount, wallet) for slot, (amount, wallet) in enumerate(((amount0, wallet0), (amount1, wallet1)))
        if amount > 0
    ], 'ambiguous STON.fi output')
    need(out_wallet == target_wallet and out_amount >= minimum and amounts_in[out_slot] == 0 and
         amounts_in[1 - out_slot] > 0 and wallet0 != wallet1, 'STON.fi asset or input mismatch')
    in_wallet = (wallet1, wallet0)[out_slot]
    in_amount = amounts_in[1 - out_slot]
    notify_parent, _ = graph.incoming(router_request, NOTIFY)
    notice_query, notice_amount, notice_owner, notice_payload = notification(graph, router_request)
    need(account(graph.txs[notify_parent]) == in_wallet and
         (notice_query, notice_amount, notice_owner) == (query, in_amount, owner) and
         notice_payload.identity() == request_identity, 'STON.fi input notification differs')
    sender_tx, _ = graph.edge(pay_tx, TRANSFER, out_wallet)
    need(transfer(graph, sender_tx) == (query, out_amount, receiver), 'STON.fi output transfer differs')
    if op(graph.txs[notify_parent].get('in_msg') or {}) == PTON:
        encoded_query, native, attached, request = pton(graph, notify_parent)
        need((encoded_query, native) == (query, in_amount) and native <= attached and
             request.identity() == request_identity, 'STON.fi pTON input differs')
        movement = jury_leg(graph, legs, observed, sender=sender_tx, source=router,
                            destination=receiver, amount=out_amount)
        side, jury, pton_tx = 'buy', out_amount, notify_parent
    else:
        graph.incoming(notify_parent, '0x178d4519')
        payout_tx, _ = graph.edge(sender_tx, PTON, receiver)
        encoded_query, native, attached, _ = pton(graph, payout_tx)
        need((encoded_query, native) == (query, out_amount) and native <= attached, 'STON.fi pTON payout differs')
        movement = jury_leg(graph, legs, observed, recipient=notify_parent, source=owner,
                            destination=router, amount=in_amount)
        side, jury, pton_tx = 'sell', in_amount, sender_tx
    proof = result('stonfi_v2', side, pool, owner, receiver, movement, jury, native, attached,
                   query_id=str(query), fees_raw=None)
    return proof, {'ston_pool': pool, 'ston_router': pay_tx, 'ston_pton': pton_tx}


def dedust_swap(graph, pool, legs, observed):
    graph.outputs(pool)
    emitted = []
    for message_id in sorted(graph.external_outputs.get(pool, ())):
        data, _ = graph.message_body(pool, message_id)
        if data.uint(32) == DEDUST_EVENT:
            emitted.append((message_id, data))
    event_id, event = exactly_one(emitted, 'missing or ambiguous DeDust swap event')
    x_to_y, amount_in, amount_out = event.uint(1), event.coins(), event.coins()
    owner, receiver = event.address(), event.address()
    need(amount_in > 0 and amount_out > 0 and owner and receiver, 'invalid DeDust swap amounts or roles')
    event.ref()  # PoolUpdatedState
    fees = event.ref()
    event.end()
    fee_on_input = fees.uint(1) == x_to_y
    fee_amounts = {name: str(fees.coins()) for name in FEE_NAMES}
    fees.end()
    pool_address = account(graph.txs[pool])
    incoming = op(graph.txs[pool]['in_msg'])
    if incoming == PAY_NATIVE:
        data, attached = payload(graph, pool, PAY_NATIVE)
        query, native, swap = data.uint(64), data.coins(), data.ref()
        data.ref()  # ExtendedPayoutConfig
        data.end()
        sender, _ = graph.incoming(pool, PAY_NATIVE)
        need(account(graph.txs[sender]) == owner and native == amount_in and native <= attached,
             'DeDust native input differs from pool event')
        output = exactly_one([
            tx for tx, message in graph.children[pool]
            if op(message) == TRANSFER and transfer(graph, tx) == (query, amount_out, receiver)
        ], 'missing or ambiguous DeDust jetton payout')
        graph.incoming(output, TRANSFER)
        movement = jury_leg(graph, legs, observed, sender=output, source=pool_address,
                            destination=receiver, amount=amount_out)
        side, jury = 'buy', amount_out
    else:
        query, jury, source, outer = notification(graph, pool)
        need(source == owner and jury == amount_in and outer.uint(32) == PAY_JETTON,
             'DeDust jetton input differs from pool event')
        swap = outer.ref()
        outer.ref()  # ExtendedPayoutConfig
        outer.end()
        wallet_tx, _ = graph.incoming(pool, NOTIFY)
        movement = jury_leg(graph, legs, observed, recipient=wallet_tx, source=owner,
                            destination=pool_address, amount=amount_in)
        payout_tx, _ = graph.edge(pool, DEDUST_PAYOUT, receiver)
        payout, attached = payload(graph, payout_tx, DEDUST_PAYOUT)
        need((payout.uint(64), payout.coins()) == (query, amount_out) and amount_out <= attached,
             'DeDust native payout differs from pool event')
        side, native = 'sell', amount_out
    need(swap.uint(32) == DEDUST_SWAP and swap.coins() <= amount_out, 'unsupported DeDust payment payload')
    swap.uint(40)  # deadline
    need(swap.maybe_ref() is None, 'pool-local proof does not classify chained DeDust payout')
    fee_asset = 'TON' if fee_on_input == (side == 'buy') else 'JURY'
    proof = result('dedust_v2', side, pool, owner, receiver, movement, jury, native, attached,
                   query_id=str(query), fees_raw=fee_amounts, fee_asset=fee_asset, event_message=event_id)
    return proof, {'dedust_cpmm': pool}


def historical_code(graph, tx_id, role, center):
    """Check finalized Toncenter state against the serialized TonAPI transaction."""
    if tx_id not in center:
        return 'missing'
    tx, raw = center[tx_id], graph.txs[tx_id]
    expected = CODE_FAMILIES[role]
    evidence(hash_id(tx['hash']) == tx_id and address(tx['account']) == account(raw) and
             integer(tx['lt']) == lt(raw) and integer(tx['now']) == integer(raw['utime']) and
             tx['finality'] == 'finalized' and tx['emulated'] is False and
             tx['description']['aborted'] is False and good(raw) and
             hash_id(tx['in_msg']['hash']) == hash_id(raw['in_msg']['hash']) and
             hash_id(tx['account_state_before']['hash']) == hash_id(raw['state_update_old']) and
             hash_id(tx['account_state_after']['hash']) == hash_id(raw['state_update_new']),
             'contradictory', 'historical transaction differs from the trace')
    after = tx['account_state_after'].get('code_hash')
    before = tx['account_state_before'].get('code_hash')
    if before is None and integer(raw.get('prev_trans_lt', 0)):
        predecessor_id = hash_id(raw['prev_trans_hash'])
        predecessor = center.get(predecessor_id)
        if predecessor is not None:
            evidence(hash_id(predecessor['hash']) == predecessor_id and
                     address(predecessor['account']) == account(raw) and
                     integer(predecessor['lt']) == integer(raw['prev_trans_lt']) and
                     predecessor['emulated'] is False and predecessor['finality'] == 'finalized' and
                     hash_id(predecessor['account_state_after']['hash']) ==
                     hash_id(tx['account_state_before']['hash']),
                     'contradictory', 'historical predecessor state differs from the trace')
            before = predecessor['account_state_after'].get('code_hash')
    if any(h is not None and hash_id(h) != expected for h in (before, after)):
        return 'unknown_version'
    return 'matched' if before is not None and after is not None else 'missing'


def inspect_settlements(graph, legs, observed, center):
    proofs, unresolved_cases = [], Counter()
    for tx_id, tx in sorted(graph.txs.items()):
        incoming = op(tx.get('in_msg') or {})
        external_swap = any(op(m) == f'0x{DEDUST_EVENT:08x}' for m in tx.get('out_msgs', []))
        if incoming == STON_SWAP:
            adapter = ston_swap
        elif external_swap and incoming in (PAY_NATIVE, NOTIFY):
            adapter = dedust_swap
        else:
            continue
        try:
            proof, roles = adapter(graph, tx_id, legs, observed)
            status = {role: historical_code(graph, h, role, center) for role, h in sorted(roles.items())}
            proofs.append({**proof, 'contracts': roles, 'historical_code': status,
                           'historical_code_status': ('unknown_version' if 'unknown_version' in status.values()
                                                      else 'missing' if 'missing' in status.values() else 'matched')})
        except (ValueError, KeyError, AttributeError, IndexError, TypeError) as ex:
            detail = unresolved(ex)
            unresolved_cases[detail['category'] + ': ' + detail['reason']] += 1
    counts = Counter(proof['movement_id'] for proof in proofs)
    conflicts = sum(count > 1 for count in counts.values())
    if conflicts:
        unresolved_cases['contradictory: competing settlements for one JURY movement'] += conflicts
    return {'rule': RULE, 'proofs': [proof for proof in proofs if counts[proof['movement_id']] == 1],
            'unresolved': dict(unresolved_cases)}
