/* Verify TON masterchain block links from an explicit key-block checkpoint. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { createHash, createPublicKey, verify } = require('node:crypto');
const { createRequire } = require('node:module');
const path = require('node:path');
const { blockId, merkleRoot, checkBlockRoot, checkStateUpdate, masterBlockExtra, evidenceIO } =
    require('./verify_boundary_proofs.cjs');
const localRequire = createRequire(path.join(__dirname,'../tools/ton-proof/package.json'));
const { Cell, Dictionary, crc32c, loadShardIdent } = localRequire('@ton/core');

const MASTER_SHARD = '8000000000000000';
const EMPTY_BLOCK = {workchain:0, shard:'0'.repeat(16), seqno:0,
    root_hash:'0'.repeat(64), file_hash:'0'.repeat(64)};
const ED25519_TL = Buffer.from('c6b41348','hex');
const BLOCK_ID_TL = Buffer.from('706e0bc5','hex');
const ED25519_SPKI = Buffer.from('302a300506032b6570032100','hex');
const SIMPLEX_CANDIDATE = 0xe8f9bcdc;
const SIMPLEX_EMPTY_CANDIDATE = 0x72b4d933;
const SIMPLEX_PARENT = 0x1a4b9af1;
const SIMPLEX_WITHOUT_PARENT = 0x22cbcca9;
const SIMPLEX_CANDIDATE_ID = Buffer.from('3fcd91b6','hex');
const SIMPLEX_SIGN = Buffer.from('f83de3a8','hex'); // consensus.dataToSign
const SIMPLEX_FINALIZE = Buffer.from('05e1a740','hex'); // consensus.simplex.finalizeVote

function masterId(block) {
    const identity = blockId(block);
    assert(block.workchain === -1 && block.shard === MASTER_SHARD && block.seqno <= 0xffffffff,
        'invalid masterchain block ID');
    return identity;
}

function blockHeader(encoded, block) {
    return masterHeader(merkleRoot(encoded),block);
}

function masterHeader(root, block) {
    masterId(block);
    checkBlockRoot(root,block);
    const header = root.refs[0].beginParse();
    assert.equal(header.loadUint(32),0x9bc7a987,'invalid block info tag');
    header.skip(32); // Version.
    assert.equal(header.loadUint(4),0,'masterchain block has shard topology flags');
    header.skip(2); // Want split and want merge.
    const key = header.loadBit();
    header.skip(1); // Vertical sequence flag.
    assert(header.loadUint(8) <= 1,'unsupported block info flags');
    assert.equal(header.loadUint(32),block.seqno,'block sequence differs');
    header.skip(32); // Vertical sequence number.
    assert.deepEqual(loadShardIdent(header),{shardPrefixBits:0,workchainId:-1,shardPrefix:0n},
        'block is not on the masterchain');
    const time = header.loadUint(32);
    assert(time > 0,'invalid block time');
    header.skip(64); // Start LT.
    const endLt = header.loadUintBig(64);
    const validatorHash = header.loadUint(32);
    const catchain = header.loadUint(32);
    header.skip(32); // Minimum referenced masterchain sequence.
    const prevKey = header.loadUint(32);
    return {root,key,time,endLt,validatorHash,catchain,prevKey};
}

function keyConfig(root) {
    const master = masterBlockExtra(root);
    assert(master.loadBit(),'block extra lacks key-block configuration');
    if (master.loadBit()) master.loadRef(); // Shard hashes.
    if (master.loadBit()) master.loadRef(); // Shard fees.
    master.loadCoins(); // Root augmentation of shard fees.
    if (master.loadBit()) master.loadRef();
    master.loadCoins();
    if (master.loadBit()) master.loadRef();
    master.loadRef(); // Previous signatures and system messages.
    master.skip(256); // Configuration address.
    const config = master.loadRef();
    master.endParse();
    return Dictionary.loadDirect(Dictionary.Keys.Int(32),Dictionary.Values.Cell(),config);
}

function validatorSet(config) {
    const cell = config.get(34);
    assert(cell,'current validator set missing from key proof');
    const data = cell.beginParse();
    const tag = data.loadUint(8);
    assert(tag === 0x11 || tag === 0x12,'unsupported validator set');
    const since = data.loadUint(32);
    const until = data.loadUint(32);
    assert(since < until,'invalid validator set interval');
    const total = data.loadUint(16);
    const main = data.loadUint(16);
    assert(main > 0 && main <= total,'invalid masterchain validator count');
    const declaredWeight = tag === 0x12 ? data.loadUintBig(64) : null;
    const key = Dictionary.Keys.Uint(16);
    const value = {parse(slice) {
        const tag = slice.loadUint(8);
        assert(tag === 0x53 || tag === 0x73,'unsupported validator description');
        assert.equal(slice.loadUint(32),0x8e81278a,'unsupported validator public key');
        const publicKey = slice.loadBuffer(32);
        const weight = slice.loadUintBig(64);
        assert(weight > 0n,'zero validator weight');
        const address = tag === 0x73 ? slice.loadBuffer(32) : Buffer.alloc(32);
        slice.endParse();
        return {publicKey,weight,address};
    }};
    const entries = tag === 0x12 ? Dictionary.load(key,value,data) : Dictionary.loadDirect(key,value,data);
    if (tag === 0x12) data.endParse();
    assert.equal(entries.size,total,'incomplete validator set');
    let weight = 0n;
    const nodes = [];
    const keys = new Set();
    for (let i=0; i<total; i++) {
        const node = entries.get(i);
        assert(node,'validator set index gap');
        const id = createHash('sha256').update(ED25519_TL).update(node.publicKey).digest('hex');
        assert(!keys.has(id),'duplicate validator public key');
        keys.add(id);
        weight += node.weight;
        if (i < main) nodes.push({...node,id});
    }
    assert(weight < (1n<<64n),'validator set weight overflows uint64');
    if (declaredWeight !== null) assert.equal(weight,declaredWeight,'validator total weight differs');
    return nodes;
}

function shuffledValidators(config, nodes, catchain) {
    const cell = config.get(28);
    // A pruned configuration proof cannot establish that this parameter is absent.
    assert(cell,'catchain configuration missing from key proof');
    const data = cell.beginParse();
    const tag = data.loadUint(8);
    assert(tag === 0xc1 || tag === 0xc2,'unsupported catchain configuration');
    let shuffle = false;
    if (tag === 0xc2) {
        assert.equal(data.loadUint(7),0,'unsupported catchain flags');
        shuffle = data.loadBit();
    }
    for (let i=0; i<4; i++) assert(data.loadUint(32) > 0,'invalid catchain configuration');
    data.endParse();
    if (!shuffle) return nodes;
    // TON masterchain ValidatorSetPRNG: SHA-512 of the big-endian seed and shard ID.
    const descriptor = Buffer.alloc(48);
    descriptor.writeBigUInt64BE(BigInt('0x'+MASTER_SHARD),32);
    descriptor.writeInt32BE(-1,40);
    descriptor.writeUInt32BE(catchain,44);
    let seed = 0n;
    let random;
    const order = [];
    for (let i=0; i<nodes.length; i++) {
        if (i%8 === 0) {
            Buffer.from(seed.toString(16).padStart(64,'0'),'hex').copy(descriptor);
            random = createHash('sha512').update(descriptor).digest();
            seed++;
        }
        const position = Number((random.readBigUInt64BE(i%8*8)*BigInt(i+1)) >> 64n);
        order[i] = order[position];
        order[position] = nodes[i];
    }
    return order;
}

function signerId(value) {
    if (typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)) return value;
    // TonAPI has also returned the hex encoding of a JSON string containing the ID.
    assert(typeof value === 'string' && /^22[0-9a-f]{128}22$/.test(value),'invalid validator ID');
    const decoded = Buffer.from(value,'hex').subarray(1,-1).toString('latin1');
    assert(/^[a-f0-9]{64}$/.test(decoded),'invalid encoded validator ID');
    return decoded;
}

function base64(value, size) {
    assert(typeof value === 'string','invalid Base64 metadata');
    const bytes = Buffer.from(value,'base64');
    assert(bytes.toString('base64') === value && (size === undefined || bytes.length === size),
        'invalid Base64 metadata');
    return bytes;
}

function tonlibBlockId(raw) {
    assert(raw?.['@type'] === 'ton.blockIdExt' && typeof raw.shard === 'string' &&
        /^-?\d{1,19}$/.test(raw.shard),'invalid Tonlib block reference');
    const signedShard = BigInt(raw.shard);
    assert.equal(BigInt.asIntN(64,signedShard),signedShard,'invalid Tonlib shard value');
    const block = {workchain:raw.workchain,shard:BigInt.asUintN(64,signedShard).toString(16).padStart(16,'0'),
        seqno:raw.seqno,root_hash:base64(raw.root_hash,32).toString('hex'),
        file_hash:base64(raw.file_hash,32).toString('hex')};
    blockId(block);
    return block;
}

function readTonlibBlock(data) {
    assert.equal(data?.['@type'],'blocks.blockData','invalid Tonlib block data');
    const block = tonlibBlockId(data.id);
    const bytes = base64(data.data);
    assert.equal(createHash('sha256').update(bytes).digest('hex'),block.file_hash,'block file hash differs');
    const cells = Cell.fromBoc(bytes);
    assert.equal(cells.length,1,'expected one full block root');
    const [root] = cells;
    checkBlockRoot(root,block);
    return {block,root};
}

function signingPayload(block, metadata) {
    assert(metadata,'missing signature metadata');
    const { id } = metadata;
    assert(id?.['@type'] === 'ton.blockIdExt' && id.shard === '-9223372036854775808',
        'invalid signature metadata block');
    assert.deepEqual(masterId({workchain:id.workchain,shard:MASTER_SHARD,seqno:id.seqno,
        root_hash:base64(id.root_hash,32).toString('hex'),file_hash:base64(id.file_hash,32).toString('hex')}),
        masterId(block),'signature metadata block differs');
    const hashPair = Buffer.from(block.root_hash+block.file_hash,'hex');
    if (metadata['@type'] === 'blocks.blockSignatures') {
        return {scheme:'ordinary',message:Buffer.concat([BLOCK_ID_TL,hashPair])};
    }
    assert.equal(metadata['@type'],'blocks.blockSignatures.simplex','unsupported block signature scheme');
    const candidate = base64(metadata.candidate);
    assert([120,124,160].includes(candidate.length),'invalid Simplex candidate length');
    const tag = candidate.readUInt32LE(0);
    assert(tag === SIMPLEX_CANDIDATE || tag === SIMPLEX_EMPTY_CANDIDATE,'unsupported Simplex candidate');
    if (tag === SIMPLEX_CANDIDATE) {
        const parent = candidate.readUInt32LE(116);
        assert((parent === SIMPLEX_PARENT && candidate.length === 160 &&
                candidate.subarray(120,124).equals(SIMPLEX_CANDIDATE_ID)) ||
            (parent === SIMPLEX_WITHOUT_PARENT && candidate.length === 120),'invalid Simplex parent');
    } else {
        assert(candidate.length === 124 && candidate.subarray(84,88).equals(SIMPLEX_CANDIDATE_ID),
            'invalid empty Simplex candidate parent');
    }
    // CandidateHashData contains a bare tonNode.blockIdExt at offset four.
    assert(candidate.readInt32LE(4) === -1 && candidate.readBigUInt64LE(8) === BigInt('0x'+MASTER_SHARD) &&
        candidate.readUInt32LE(16) === block.seqno && candidate.subarray(20,84).equals(hashPair),
        'Simplex candidate block differs');
    const slot = Buffer.alloc(4);
    assert(Number.isInteger(metadata.slot) && metadata.slot >= 0 && metadata.slot <= 0xffffffff,
        'invalid Simplex slot');
    slot.writeUInt32LE(metadata.slot);
    const vote = Buffer.concat([SIMPLEX_FINALIZE,SIMPLEX_CANDIDATE_ID,slot,
        createHash('sha256').update(candidate).digest()]);
    // TL bytes use a one-byte length for this 44-byte vote and pad the field to four bytes.
    const message = Buffer.concat([SIMPLEX_SIGN,base64(metadata.session_id,32),
        Buffer.from([vote.length]),vote,Buffer.alloc(3)]);
    return {scheme:'simplex',message};
}

function checkSignatures(link, source, target, metadata) {
    assert(source.key && target.prevKey === link.from.seqno,'signed link lacks its previous key block');
    const { catchain_seqno, validator_set_hash, signatures } = link.signatures;
    assert.equal(catchain_seqno,target.catchain,'catchain sequence differs');
    assert.equal(validator_set_hash,target.validatorHash,'declared validator hash differs');
    const config = keyConfig(source.root);
    const nodes = shuffledValidators(config,validatorSet(config),target.catchain);
    const serialized = Buffer.alloc(12+72*nodes.length);
    serialized.writeInt32LE(-1877581587,0); // Validator set hash domain from TON block.cpp.
    serialized.writeUInt32LE(target.catchain,4);
    serialized.writeUInt32LE(nodes.length,8);
    let totalWeight = 0n;
    for (const [index,node] of nodes.entries()) {
        const offset = 12+index*72;
        node.publicKey.copy(serialized,offset);
        serialized.writeBigUInt64LE(node.weight,offset+32);
        node.address.copy(serialized,offset+40);
        totalWeight += node.weight;
    }
    assert.equal(crc32c(serialized).readUInt32LE(),target.validatorHash,'computed validator hash differs');
    const selected = new Map(nodes.map(node => [node.id,node]));
    const {scheme,message} = signingPayload(link.to,metadata);
    assert(Array.isArray(signatures) && signatures.length > 0,'missing block signatures');
    let signedWeight = 0n;
    const seen = new Set();
    for (const entry of signatures) {
        const id = signerId(entry.node_id_short);
        assert(!seen.has(id),'duplicate validator signature');
        seen.add(id);
        const node = selected.get(id);
        assert(node,'signature from unknown masterchain validator');
        assert(typeof entry.signature === 'string' && /^[a-f0-9]{128}$/.test(entry.signature),
            'invalid signature encoding');
        const key = createPublicKey({key:Buffer.concat([ED25519_SPKI,node.publicKey]),format:'der',type:'spki'});
        assert(verify(null,message,key,Buffer.from(entry.signature,'hex')),'invalid Ed25519 signature');
        signedWeight += node.weight;
    }
    assert(3n*signedWeight > 2n*totalWeight,'insufficient signed validator weight');
    return {block_seqno:link.to.seqno,catchain_seqno,validator_set_hash,signature_scheme:scheme,signatures:seen.size,
        signed_weight:String(signedWeight),total_weight:String(totalWeight)};
}

function verifySignedMasterBoc(checkpoint, checkpointRoot, raw, metadata) {
    const source = masterHeader(checkpointRoot,checkpoint);
    const {block,root} = readTonlibBlock(raw);
    const header = masterHeader(root,block);
    assert(block.seqno > checkpoint.seqno && header.time >= source.time,'invalid signed block order');
    assert(Array.isArray(metadata?.signatures),'missing Tonlib signatures');
    const signatures = metadata.signatures.map(entry => ({
        node_id_short:base64(entry.node_id_short,32).toString('hex'),
        signature:base64(entry.signature,64).toString('hex'),
    }));
    const link = {from:checkpoint,to:block,signatures:{catchain_seqno:header.catchain,
        validator_set_hash:header.validatorHash,signatures}};
    return {block,header,quorum:checkSignatures(link,source,header,metadata)};
}

function oldBlockLeaf(cell, seqno) {
    // Follow one path of the augmented Hashmap in OldMcBlocksInfo. Siblings can be pruned.
    const key = seqno.toString(2).padStart(32,'0');
    let offset = 0;
    while (true) {
        const slice = cell.beginParse();
        const remaining = 32-offset;
        let length = 0;
        let repeated = null;
        if (!slice.loadBit()) {
            while (slice.loadBit()) assert(++length <= remaining,'invalid short dictionary label');
        } else {
            if (slice.loadBit()) repeated = slice.loadBit();
            length = slice.loadUint(Math.ceil(Math.log2(remaining+1)));
            assert(length <= remaining,'invalid dictionary label length');
        }
        for (let i=0; i<length; i++) {
            assert.equal(repeated ?? slice.loadBit(),key[offset] === '1','previous block is absent');
            offset++;
        }
        slice.skip(65); // KeyMaxLt augmentation precedes the leaf value.
        if (offset === 32) return slice;
        assert.equal(slice.remainingRefs,2,'invalid previous block dictionary fork');
        assert.equal(slice.remainingBits,0,'invalid previous block dictionary augmentation');
        cell = cell.refs[Number(key[offset])];
        offset++;
    }
}

function checkBackward(link, source, target) {
    const {stateCell} = checkStateUpdate(source.root,merkleRoot(link.state_proof),link.from,source.time);
    assert.equal(stateCell.refs.length,4,'master state lacks custom data');
    const master = stateCell.refs[3].beginParse();
    assert.equal(master.loadUint(16),0xcc26,'invalid masterchain state extra');
    if (master.loadBit()) master.loadRef(); // Shard hashes.
    master.loadRef(); // Configuration dictionary.
    const state = master.loadRef().beginParse();
    assert(state.loadUint(16) <= 1,'unsupported masterchain state flags');
    state.skip(65); // Validator info.
    assert(state.loadBit(),'master state lacks previous blocks');
    const previous = oldBlockLeaf(state.loadRef(),link.to.seqno);
    assert.equal(previous.loadBit(),target.key,'previous block key flag differs');
    assert.equal(previous.loadUintBig(64),target.endLt,'previous block end LT differs');
    assert.equal(previous.loadUint(32),link.to.seqno,'previous block sequence differs');
    assert.equal(previous.loadBuffer(32).toString('hex'),link.to.root_hash,'previous block root differs');
    assert.equal(previous.loadBuffer(32).toString('hex'),link.to.file_hash,'previous block file hash differs');
    previous.endParse();
}

function emptyLink(link, forward) {
    assert.deepEqual(link.from,EMPTY_BLOCK,'unexpected inactive block link');
    assert.deepEqual(link.to,EMPTY_BLOCK,'unexpected inactive block link');
    assert(link.to_key_block === false && link.dest_proof === '', 'unexpected inactive block proof');
    if (forward) {
        assert(link.config_proof === '', 'unexpected inactive config proof');
        assert.deepEqual(link.signatures,{validator_set_hash:0,catchain_seqno:0,signatures:[]},
            'unexpected inactive signatures');
    } else {
        assert(link.proof === '' && link.state_proof === '', 'unexpected inactive state proof');
    }
}

function verifyBlockProof(checkpoint, boundary, proof, forwardSignatures) {
    assert.equal(proof.complete,true,'incomplete proof chain');
    assert.deepEqual(masterId(proof.from),masterId(checkpoint),'checkpoint differs');
    assert.deepEqual(masterId(proof.to),masterId(boundary),'requested block differs');
    assert(checkpoint.seqno < boundary.seqno,'checkpoint must precede boundary');
    assert(Array.isArray(proof.steps) && proof.steps.length > 0,'empty proof chain');
    let cursor = checkpoint;
    let last;
    let backwardLinks = 0;
    const quorums = [];
    for (const step of proof.steps) {
        const forward = step.lite_server_block_link_forward;
        const back = step.lite_server_block_link_back;
        const isForward = forward?.from?.seqno > 0;
        const isBack = back?.from?.seqno > 0;
        assert(isForward !== isBack,'expected exactly one active block link');
        if (forward && !isForward) emptyLink(forward,true);
        if (back && !isBack) emptyLink(back,false);
        const link = isForward ? forward : back;
        assert.deepEqual(masterId(link.from),masterId(cursor),'discontinuous proof chain');
        masterId(link.to);
        assert(isForward ? link.to.seqno > link.from.seqno : link.to.seqno < link.from.seqno,
            'incorrect block link direction');
        const source = blockHeader(isForward ? link.config_proof : link.proof,link.from);
        if (!last) assert(source.key && source.time === checkpoint.time,'invalid checkpoint header');
        const target = blockHeader(link.dest_proof,link.to);
        assert.equal(target.key,link.to_key_block,'destination key block flag differs');
        assert(isForward ? target.time >= source.time : target.time <= source.time,'block link time order differs');
        if (isForward) quorums.push(checkSignatures(link,source,target,forwardSignatures?.[link.to.seqno]));
        else {
            checkBackward(link,source,target);
            backwardLinks++;
        }
        cursor = link.to;
        last = target;
    }
    assert.deepEqual(masterId(cursor),masterId(boundary),'proof chain does not reach requested block');
    assert.equal(last.time,boundary.time,'final block time differs');
    assert(quorums.length > 0,'proof contains no signed forward link');
    return {forward_links:quorums.length,backward_links:backwardLinks,quorums};
}

function providerBlock(raw) {
    function normalized(value) {
        return typeof value === 'string' && /^[a-f0-9]{64}$/.test(value) ? value :
            base64(value,32).toString('hex');
    }
    return {workchain:raw.workchain ?? raw.workchain_id,shard:raw.shard,seqno:raw.seqno,
        root_hash:normalized(raw.root_hash),file_hash:normalized(raw.file_hash),time:Number(raw.gen_utime)};
}

async function verifyArchive(folder, candidate) {
    const {digest,checked,write} = await evidenceIO();
    const block = checked(path.join(folder,'block.json'));
    assert.equal(block.version,1,'unknown boundary record version');
    const saved = path.join(folder,'finality.json');
    const evidence = checked(candidate ?? saved);
    assert(evidence.version === 1 && evidence.block_digest === block.digest,'finality boundary digest differs');
    assert.deepEqual(evidence.boundary,block.boundary,'finality boundary differs');
    assert(evidence.key_alternate?.key_block === true &&
        evidence.key.seqno === block.alternate.prev_key_block_seqno,'checkpoint key block differs');
    assert.equal(evidence.key_center?.blocks?.length,1,'ambiguous checkpoint provenance');
    assert.deepEqual(providerBlock(evidence.key_center.blocks[0]),evidence.key,'primary checkpoint differs');
    assert.deepEqual(providerBlock(evidence.key_alternate),evidence.key,'alternate checkpoint differs');
    const verified = verifyBlockProof(evidence.key,block.boundary,evidence.raw,evidence.forward_signatures);
    const payload = {version:1,boundary:block.boundary,block_digest:block.digest,checkpoint:evidence.key,
        finality_digest:evidence.digest,...verified,
        scope:'validator signatures and masterchain ancestry relative to the provider-corroborated key block'};
    const status = {...payload,digest:digest(payload)};
    if (candidate) {
        if (fs.existsSync(saved)) {
            assert.equal(checked(saved).digest,evidence.digest,'saved finality evidence differs');
        } else {
            write(saved,evidence,{exclusive:true});
        }
    }
    write(path.join(folder,'finality-status.json'),status);
    return status;
}

if (require.main === module) {
    const [folder,candidate] = process.argv.slice(2);
    assert(folder,'usage: verify_boundary_finality.cjs BOUNDARY_DIRECTORY [CANDIDATE_JSON]');
    verifyArchive(folder,candidate).then(status => console.log(JSON.stringify(status))).catch(error => {
        console.error(error);
        process.exitCode = 1;
    });
}

module.exports = { verifyBlockProof, verifyArchive, masterHeader, tonlibBlockId, readTonlibBlock, verifySignedMasterBoc };
