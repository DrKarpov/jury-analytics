"""TonAPI causal graph and transaction BOC checks shared by economic adapters."""
from indexer import integer, hash_id
from provider import address
from discrepancy import tree_index
from wallet_stateinit import boc
from wallet_history import row
from ton_cell import CellSlice, message_body

TRANSFER, INTERNAL = '0x0f8a7ea5', '0x178d4519'

def need(ok, why):
    if not ok:
        raise ValueError(why)


def one(items, why):
    need(len(items) == 1, why + ': ' + str(len(items)))
    return items[0]


def account(tx):
    return address(tx['account']['address'])


def peer(message, role):
    return address(message[role]['address'])


def op(message):
    return str(message.get('op_code', '')).lower()


def good(tx):
    return tx.get('success') is True and tx.get('aborted') is False


def uid(tx):
    return hash_id(tx['hash'])


def lt(tx):
    return integer(tx['lt'])


def body(message):
    return message['decoded_body']


class Graph:
    def __init__(self, tree, trace):
        self.txs = tree_index(tree, trace)
        self.parents = {}
        self.children = {tx_id: [] for tx_id in self.txs}
        stack = [tree]
        seen = set()
        while stack:
            node = stack.pop()
            tx = node['transaction']
            tx_id = uid(tx)
            actual = set()
            for child in node.get('children') or []:
                receiver = child['transaction']
                recipient_id = uid(receiver)
                message = receiver['in_msg']
                message_id = hash_id(message['hash'])
                need(recipient_id not in self.parents and message_id not in seen, 'duplicate causal message')
                need(message.get('msg_type') == 'int_msg' and
                     peer(message, 'source') == account(tx) and
                     peer(message, 'destination') == account(receiver) and lt(tx) < lt(receiver),
                     'invalid message edge')
                if message.get('created_lt') is not None:
                    need(lt(tx) < integer(message['created_lt']) < lt(receiver), 'invalid message logical time')
                self.parents[recipient_id] = (tx_id, message)
                self.children[tx_id].append((recipient_id, message))
                seen.add(message_id)
                actual.add(message_id)
                stack.append(child)
            declared = {hash_id(m['hash']) for m in tx.get('out_msgs', []) if m.get('msg_type') == 'int_msg'}
            if declared:
                need(declared == actual, 'incomplete trace outputs')
        need(set(self.parents) == set(self.txs) - {trace}, 'incomplete trace graph')

    def edge(self, tx_id, opcode, dest=None):
        recipient, message = one([
            (recipient, message) for recipient, message in self.children[tx_id]
            if op(message) == opcode and (dest is None or account(self.txs[recipient]) == dest)
        ], 'missing or ambiguous ' + opcode)
        need(good(self.txs[tx_id]) and good(self.txs[recipient]) and message.get('bounced') is False,
             'failed route edge')
        return recipient, message

    def incoming(self, tx_id, opcode):
        sender, message = self.parents[tx_id]
        need(op(message) == opcode and good(self.txs[sender]) and good(self.txs[tx_id]) and
             message.get('bounced') is False, 'invalid causal ' + opcode)
        return sender, message

    def bind(self, indexed):
        tx_id = indexed['tx']
        tx = self.txs[tx_id]
        need(not indexed['aborted'] and good(tx) and lt(tx) == integer(indexed['lt']) and
             integer(tx['utime']) == indexed['time'], 'indexed transfer binding')
        sender, message = self.incoming(tx_id, TRANSFER)
        amount = integer(indexed['amount_raw'])
        request = body(message)
        query = integer(request['query_id'])
        need(amount > 0 and account(self.txs[sender]) == indexed['source'] and
             integer(request['amount']) == amount and address(request['destination']) == indexed['destination'],
             'transfer decoded amount/owner mismatch')
        recipient, message = self.edge(tx_id, INTERNAL)
        delivery = body(message)
        need(integer(delivery['amount']) == amount and integer(delivery['query_id']) == query and
             address(delivery['from']) == indexed['source'], 'delivery body mismatch')
        return sender, recipient, query


class TraceEvidenceError(ValueError):
    def __init__(self, category, reason):
        super().__init__(reason)
        self.category = category


def evidence(ok, category, reason):
    if not ok:
        raise TraceEvidenceError(category, reason)


def outgoing_hashes(cells, node, width=15, prefix=0):
    """Read Hashmap 15 ^(Message Any) keys and referenced message cells."""
    cell = cells[node]
    bits, refs = cell['bits'], cell['refs']
    need(bool(bits), 'missing outgoing dictionary label')
    if bits[0] == '0':
        stop = bits.index('0', 1)
        size = stop - 1
        label = bits[stop + 1:]
        need(len(label) == size, 'invalid short outgoing dictionary label')
    else:
        length_bits = width.bit_length()
        offset = 3 if bits.startswith('11') else 2
        need(len(bits) >= offset + length_bits, 'truncated outgoing dictionary label')
        size = int(bits[offset:offset + length_bits] or '0', 2)
        label = bits[offset + length_bits:]
        if offset == 3:
            need(not label, 'invalid repeated outgoing dictionary label')
            label = bits[2] * size
        need(len(label) == size, 'invalid long outgoing dictionary label')
    need(size <= width, 'outgoing dictionary label exceeds key width')
    rest = width - size
    prefix = (prefix << size) | int(label or '0', 2)
    if rest == 0:
        need(len(refs) == 1, 'invalid outgoing dictionary leaf')
        return {prefix: cells[refs[0]]}
    need(len(refs) == 2, 'invalid outgoing dictionary fork')
    return {**outgoing_hashes(cells, refs[0], rest - 1, prefix << 1),
            **outgoing_hashes(cells, refs[1], rest - 1, (prefix << 1) | 1)}


def transaction_messages(tx, tx_id, *, include_cells=False):
    """Check the serialized transaction and recover exact in/out message references."""
    try:
        cells, root_index = boc(bytes.fromhex(tx['raw']), allow_library_references=True)
    except (ValueError, KeyError, TypeError) as ex:
        raise TraceEvidenceError('provider_format', 'unsupported transaction BOC: ' + str(ex)) from ex
    root = cells[root_index]
    evidence(root['hash'].hex() == tx_id, 'contradictory', 'transaction BOC hash differs')
    bits = root['bits']
    evidence(bits.startswith('0111') and len(bits) >= 695 and len(root['refs']) >= 3,
             'provider_format', 'unsupported transaction header')
    evidence(f'{int(bits[4:260], 2):064x}' == account(tx).split(':')[1] and
             int(bits[260:324], 2) == lt(tx) and int(bits[644:676], 2) == integer(tx['utime']),
             'contradictory', 'transaction BOC account, LT or time differs')
    # TL-B transaction header: 15-bit outmsg_cnt follows account, LT,
    # predecessor hash/LT and timestamp. Message references are in the first ref.
    count = int(bits[676:691], 2)
    messages = cells[root['refs'][0]]
    flags, refs = messages['bits'], messages['refs']
    evidence(len(flags) == 2 and len(refs) == flags.count('1'), 'provider_format',
             'invalid transaction message references')
    inbound = cells[refs[0]] if flags[0] == '1' else None
    try:
        outgoing = outgoing_hashes(cells, refs[-1]) if flags[1] == '1' else {}
    except ValueError as ex:
        raise TraceEvidenceError('provider_format', str(ex)) from ex
    messages = {cell['hash'].hex(): cell for cell in outgoing.values()}
    evidence(sorted(outgoing) == list(range(count)) and len(messages) == count,
             'contradictory', 'transaction outgoing dictionary differs from count')
    internal = {h for h, cell in messages.items() if cell['bits'].startswith('0')}
    external = {h for h, cell in messages.items() if cell['bits'].startswith('11')}
    evidence(len(internal) + len(external) == count, 'provider_format', 'unsupported outgoing message type')
    if include_cells:
        state_update = cells[root['refs'][1]]
        state = state_update['bits']
        evidence(len(state) == 520 and state.startswith('01110010') and not state_update['refs'],
                 'provider_format', 'unsupported transaction state update')
        previous_lt = int(bits[580:644], 2)
        evidence(previous_lt == integer(tx.get('prev_trans_lt', 0)) and
                 (previous_lt == 0 or f'{int(bits[324:580], 2):064x}' == hash_id(tx['prev_trans_hash'])) and
                 f'{int(state[8:264], 2):064x}' == hash_id(tx['state_update_old']) and
                 f'{int(state[264:520], 2):064x}' == hash_id(tx['state_update_new']),
                 'contradictory', 'transaction BOC predecessor or state differs')
        return cells, inbound, messages
    return inbound, internal, external


class VerifiedTrace(Graph):
    """TonAPI graph with BOC-checked message coverage, validated on demand."""

    def __init__(self, tree, trace):
        try:
            super().__init__(tree, trace)
        except ValueError as ex:
            category = 'incomplete' if str(ex) in ('incomplete trace outputs', 'incomplete trace graph') else 'contradictory'
            raise TraceEvidenceError(category, str(ex)) from ex
        self.messages = {}
        self.external_outputs = {}

    def outputs(self, tx_id):
        if tx_id in self.messages:
            return self.messages[tx_id]
        tx = self.txs[tx_id]
        inbound, outgoing, external = transaction_messages(tx, tx_id)
        msg = tx.get('in_msg')
        evidence(bool(inbound) == bool(msg), 'incomplete', 'transaction input missing from response')
        if inbound:
            bits = inbound['bits']
            if msg.get('msg_type') == 'ext_in_msg':
                # TonAPI may expose a normalized external-message hash.
                evidence(bits.startswith('10'), 'contradictory', 'transaction input is not external')
            else:
                evidence(msg.get('msg_type') == 'int_msg' and len(bits) >= 4 and bits[0] == '0' and
                         inbound['hash'].hex() == hash_id(msg['hash']) and
                         msg.get('bounce') is (bits[2] == '1') and msg.get('bounced') is (bits[3] == '1'),
                         'contradictory', 'transaction BOC internal input differs')
        children = {hash_id(message['hash']): message for _, message in self.children[tx_id]}
        evidence(set(children) <= outgoing, 'contradictory', 'trace child is absent from outgoing BOC')
        evidence(outgoing == set(children), 'incomplete', 'trace missed serialized outgoing messages')
        declared = tx['out_msgs']
        if declared:
            reported = {hash_id(item['hash']): item for item in declared}
            evidence(len(reported) == len(declared) and
                     all((item.get('msg_type') == 'int_msg' and h in outgoing) or
                         (item.get('msg_type') == 'ext_out_msg' and h in external) for h, item in reported.items()),
                     'contradictory', 'declared outgoing messages differ from BOC')
        if external:
            self.external_outputs[tx_id] = external
        self.messages[tx_id] = list(children.values()) + [
            item for item in declared if hash_id(item['hash']) in external
        ]
        return self.messages[tx_id]

    def message_body(self, tx_id, emitted=None):
        """Bind decoded TL-B input or external output to its transaction BOC."""
        self.outputs(tx_id)
        cells, inbound, outputs = transaction_messages(self.txs[tx_id], tx_id, include_cells=True)
        if emitted is None:
            wire, provider = inbound, self.txs[tx_id]['in_msg']
        else:
            evidence(emitted in self.external_outputs.get(tx_id, ()), 'contradictory', 'external output is absent')
            reported = [m for m in self.messages[tx_id] if hash_id(m['hash']) == emitted]
            evidence(len(reported) == 1, 'incomplete', 'external output body unavailable')
            wire, provider = outputs[emitted], reported[0]
        try:
            source, destination, value, payload = message_body(cells, wire)
            provider_cells, root = boc(bytes.fromhex(provider['raw_body']), allow_library_references=True)
            reported = CellSlice(provider_cells, provider_cells[root])
        except (TypeError, KeyError, ValueError) as ex:
            raise TraceEvidenceError('provider_format', str(ex)) from ex
        evidence(payload.identity() == reported.identity(), 'contradictory', 'transaction message body differs from provider')
        evidence(source == peer(provider, 'source') and (destination is None or
                 (destination == peer(provider, 'destination') and value == integer(provider['value']))),
                 'contradictory', 'transaction message header differs from provider')
        return payload, value


def bind_compared_endpoints(graph, movement, observed):
    sender, recipient = movement['sender_tx'], movement['recipient_tx']
    evidence(sender in graph.txs and recipient in graph.txs, 'incomplete', 'delivery endpoint absent from raw trace')
    for tx_id in (sender, recipient):
        wallet, saved = observed[tx_id]
        raw = graph.txs[tx_id]
        normalized = row({**raw, 'out_msgs': graph.outputs(tx_id)}, wallet, True)
        evidence(all(saved.get(k) == v for k, v in normalized.items()) and
                 raw.get('success') == saved['alternate_success'] and good(raw),
                 'contradictory', 'raw trace endpoint differs from independently compared row')
    parent = graph.parents.get(recipient)
    evidence(parent and parent[0] == sender and hash_id(parent[1]['hash']) == movement['movement_id'],
             'contradictory', 'canonical delivery identity differs')
    return parent[1]
