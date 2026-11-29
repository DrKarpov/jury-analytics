"""Fetch candidate finality evidence for a previously saved master block."""
import argparse
import json
import time
from functools import partial
from pathlib import Path
from urllib.parse import quote

from balance_boundary import block_boundary, load_boundary
from boundary_account_state import MASTER_SHARD, block_parameter
from continuation_shadow import require
from genesis_checkpoint import checked, signed
from provider import masterchain_signatures, paired, request, tonapi_request
from recovery import read


def capture(folder, center=request, alternate=tonapi_request, signatures=masterchain_signatures):
    saved = checked(read(folder/'block.json'))
    boundary, block_digest = load_boundary(folder, int(folder.name), center, alternate, capture=False)
    existing = folder/'finality.json'
    if existing.exists():
        evidence = checked(read(existing))
        require(evidence['version'] == 1 and evidence['block_digest'] == block_digest and
                evidence['boundary'] == boundary, 'saved finality evidence mismatch')
        return evidence
    previous = saved['alternate']['prev_key_block_seqno']
    require(type(previous) is int and 0 < previous < boundary['seqno'], 'invalid previous key block')
    deadline = time.monotonic()+65
    if center is request:
        center = partial(center, deadline=deadline)
    if alternate is tonapi_request:
        alternate = partial(alternate, deadline=deadline)
    identifier = quote(f'(-1,{MASTER_SHARD},{previous})', safe='')
    key_center, key_alternate = paired(
        lambda: center('blocks', {'workchain':-1, 'shard':MASTER_SHARD, 'seqno':previous, 'limit':2}),
        lambda: alternate('blockchain/blocks/'+identifier, {}),
    )
    key = block_boundary(key_center, key_alternate)
    require(key['seqno'] == previous and key_alternate['key_block'] is True,
            'provider did not return the preceding key block')
    raw = alternate('liteserver/get_block_proof', {'known_block':block_parameter(key),
                    'target_block':block_parameter(boundary), 'mode':1})
    require(raw['complete'] is True, 'liteserver returned an incomplete proof chain')
    forward_signatures = {}
    for step in raw['steps']:
        forward = step.get('lite_server_block_link_forward')
        if forward and forward['from']['seqno'] > 0:
            seqno = forward['to']['seqno']
            if str(seqno) not in forward_signatures:
                forward_signatures[str(seqno)] = signatures(seqno, deadline=deadline)
    return signed({'version':1, 'boundary':boundary, 'block_digest':block_digest, 'key':key,
                   'key_center':key_center, 'key_alternate':key_alternate, 'raw':raw,
                   'forward_signatures':forward_signatures})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    print(json.dumps(capture(parser.parse_args().directory), sort_keys=True))
