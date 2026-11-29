/* Verify liteserver Merkle inclusion relative to a corroborated master block. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');
const { createHash } = require('node:crypto');
const localRequire = createRequire(path.join(__dirname, '../tools/ton-proof/package.json'));
const { Cell, Dictionary, CellType, loadDepthBalanceInfo, loadShardIdent } = localRequire('@ton/core');

const MASTER_ACCOUNT = '-1:bf7e01ea11ccc2b302e99c112822f832aee254be7fd00ede5046379c63cc3796';
const HASH = /^[a-f0-9]{64}$/;
const SHARD = /^[a-f0-9]{16}$/;
const ACCOUNT = /^(?:-1|0):[a-f0-9]{64}$/;

function blockId(block) {
    const result = [block.workchain, block.shard, block.seqno, block.root_hash, block.file_hash];
    assert(Number.isInteger(block.workchain) && SHARD.test(block.shard) && BigInt('0x'+block.shard) > 0n &&
        Number.isSafeInteger(block.seqno) && block.seqno > 0 && HASH.test(block.root_hash) && HASH.test(block.file_hash),
        'invalid extended block ID');
    return result;
}

function readBoc(hex) {
    assert(typeof hex === 'string' && hex.length % 2 === 0 && /^[a-fA-F0-9]+$/.test(hex), 'malformed hex BOC');
    return Cell.fromBoc(Buffer.from(hex,'hex'));
}

function hash(cell) {
    return cell.hash(0).toString('hex');
}

function unwrap(proof) {
    assert.equal(proof.type, CellType.MerkleProof, 'expected a Merkle proof cell');
    assert.equal(proof.refs.length, 1, 'invalid Merkle proof references');
    return proof.refs[0];
}

function merkleRoot(encoded) {
    const roots = readBoc(encoded);
    assert.equal(roots.length,1,'expected one Merkle proof root');
    return unwrap(roots[0]);
}

function stateProof(encoded, block, latestTime) {
    const proof = readBoc(encoded);
    assert.equal(proof.length, 2, 'expected block and state proofs');
    const blockCell = unwrap(proof[0]);
    const stateCell = unwrap(proof[1]);
    checkBlockRoot(blockCell, block);
    return checkStateUpdate(blockCell, stateCell, block, latestTime);
}

function checkBlockRoot(blockCell, block) {
    assert.equal(hash(blockCell), block.root_hash, 'block proof root differs');
    const header = blockCell.beginParse();
    assert.equal(header.loadUint(32), 0x11ef55aa, 'invalid block tag');
    assert.equal(header.loadInt(32), -239, 'unexpected network');
    assert.equal(header.remainingBits, 0, 'invalid block root');
    assert.equal(blockCell.refs.length, 4, 'invalid block references');
}

function checkStateUpdate(blockCell, stateCell, block, latestTime) {
    const update = blockCell.refs[2];
    assert.equal(update.type, CellType.MerkleUpdate, 'block lacks a Merkle state update');
    const updateSlice = update.beginParse(true);
    assert.equal(updateSlice.loadUint(8), CellType.MerkleUpdate);
    updateSlice.skip(256); // Old state hash.
    const newHash = updateSlice.loadBuffer(32).toString('hex');
    assert.equal(hash(stateCell), newHash, 'state proof does not match block update');
    assert.equal(hash(update.refs[1]), newHash, 'state update target reference differs');

    const body = stateCell.beginParse();
    assert.equal(body.loadUint(32), 0x9023afe2, 'unsupported shard state');
    assert.equal(body.loadInt(32), -239, 'unexpected network');
    const ident = loadShardIdent(body);
    assert(ident.shardPrefixBits <= 60, 'unsupported shard prefix');
    const encodedShard = ident.shardPrefix | (1n << BigInt(63-ident.shardPrefixBits));
    assert.equal(encodedShard.toString(16).padStart(16,'0'), block.shard, 'state shard differs');
    assert.equal(ident.workchainId, block.workchain, 'state workchain differs');
    assert.equal(body.loadUint(32), block.seqno, 'state block sequence differs');
    body.skip(32); // Vertical sequence number.
    const stamp = body.loadUint(32);
    assert(stamp > 0 && stamp <= latestTime, 'state comes after the pinned master block');
    return { stateCell, stamp, depth:ident.shardPrefixBits };
}

function checkShardDescriptor(master, shard, depth) {
    assert.equal(master.refs.length, 4, 'master state lacks shard descriptors');
    const extra = master.refs[3].beginParse();
    assert.equal(extra.loadUint(16), 0xcc26, 'invalid masterchain state extra');
    checkShardHashes(extra,shard,depth);
}

function checkShardHashes(slice, shard, depth) {
    const workchains = Dictionary.load(Dictionary.Keys.Int(32),Dictionary.Values.Cell(),slice);
    let node = workchains.get(shard.workchain);
    assert(node, 'workchain is absent from the master proof');
    const id = BigInt('0x'+shard.shard);
    for (let branch = 0; branch < depth; branch++) {
        const fork = node.beginParse();
        assert.equal(fork.loadBit(), true, 'shard proof ends before target prefix');
        assert.equal(fork.remainingRefs, 2, 'invalid shard descriptor fork');
        const choice = Number((id >> BigInt(63-branch)) & 1n);
        node = node.refs[choice];
    }
    const leaf = node.beginParse();
    assert.equal(leaf.loadBit(), false, 'target shard descriptor is not a leaf');
    assert([0xa,0xb].includes(leaf.loadUint(4)), 'invalid shard descriptor tag');
    assert.equal(leaf.loadUint(32), shard.seqno, 'shard descriptor block sequence differs');
    leaf.skip(32+64+64);
    assert.equal(leaf.loadBuffer(32).toString('hex'), shard.root_hash, 'shard root is not in the master state');
    assert.equal(leaf.loadBuffer(32).toString('hex'), shard.file_hash, 'shard file hash is not in the master state');
}

function masterBlockExtra(block) {
    const extra = block.refs[3].beginParse();
    assert.equal(extra.loadUint(32),0x4a33f6fd,'invalid block extra tag');
    extra.skip(512); // Random seed and creator.
    for (let i=0; i<3; i++) extra.loadRef();
    assert(extra.loadBit(),'block lacks masterchain extra');
    const master = extra.loadRef().beginParse();
    assert.equal(master.loadUint(16),0xcca5,'invalid masterchain block extra');
    return master;
}

function verifyAccountProof(raw, boundary, account, tip) {
    assert(ACCOUNT.test(account), 'invalid account identity');
    const [wc, address] = account.split(':');
    assert.deepEqual(blockId(raw.id), blockId(boundary), 'response names a different master block');
    blockId(raw.shardblk);
    assert.equal(raw.shardblk.workchain, Number(wc), 'wrong account workchain');
    const shard = stateProof(raw.proof,raw.shardblk,boundary.time);
    if (Number(wc) === -1) {
        assert.deepEqual(blockId(raw.shardblk),blockId(boundary), 'master account shard differs');
        assert.equal(shard.stamp,boundary.time, 'master time differs');
    } else {
        const master = stateProof(raw.shard_proof,boundary,boundary.time);
        assert.equal(master.stamp,boundary.time, 'master time differs');
        checkShardDescriptor(master.stateCell,raw.shardblk,shard.depth);
    }

    return verifyStateAccount(raw.state,shard.stateCell,address,tip);
}

function verifyStateAccount(rawState, stateCell, address, tip) {
    const accounts = Dictionary.load(Dictionary.Keys.BigUint(256),{
        parse: slice => {
            loadDepthBalanceInfo(slice);
            return { state:slice.loadRef(), tx:slice.loadUintBig(256), lt:slice.loadUintBig(64) };
        }
    },stateCell.refs[1].beginParse());
    const entry = accounts.get(BigInt('0x'+address));
    assert(entry, 'account is absent from the proved dictionary path');
    const state = readBoc(rawState);
    assert.equal(state.length, 1, 'account response must contain one state root');
    assert.equal(hash(entry.state),hash(state[0]), 'account BOC is not in the proved dictionary');
    assert.equal(hash(entry.state),tip.state_after, 'proved account state differs from chain replay');
    assert.equal(entry.tx.toString(16).padStart(64,'0'),tip.tx, 'proved last transaction differs from chain replay');
    assert.equal(entry.lt,BigInt(tip.lt), 'proved last LT differs from chain replay');
    return hash(entry.state);
}

function verifyShardPrestate(raw, predecessor, wallet, first, latestTime) {
    assert(ACCOUNT.test(wallet), 'invalid account identity');
    const [wc,address] = wallet.split(':');
    assert(Number(wc) !== -1 && Number(wc) === predecessor.workchain,'wrong prestate workchain');
    assert.deepEqual(blockId(raw.id),blockId(predecessor),'prestate response names a different block');
    assert.deepEqual(blockId(raw.shardblk),blockId(predecessor),'prestate shard differs');
    const shard = stateProof(raw.proof,predecessor,latestTime);
    verifyStateAccount(raw.state,shard.stateCell,address,
        {state_after:first.state_before,tx:first.previous_tx,lt:first.previous_lt});
    return Buffer.from(raw.state,'hex').toString('base64');
}

function read(file) {
    return JSON.parse(fs.readFileSync(file,'utf8'), (_, value, context) => {
        if (typeof value === 'number' && !Number.isSafeInteger(value) && /^-?\d+$/.test(context?.source)) {
            return BigInt(context.source);
        }
        return value;
    });
}

function canonicalEvidence(value, canonical) {
    if (typeof value === 'bigint') return value.toString();
    if (Array.isArray(value)) return '[' + value.map(item => canonicalEvidence(item,canonical)).join(',') + ']';
    if (value && typeof value === 'object') {
        const keys = Object.keys(value).sort();
        return '{' + keys.map(key => JSON.stringify(key)+':'+canonicalEvidence(value[key],canonical)).join(',') + '}';
    }
    return canonical(value);
}

async function evidenceIO() {
    const { canonical } = await import('../docs/integrity.mjs');
    function digest(value) {
        return createHash('sha256').update(canonicalEvidence(value,canonical)).digest('hex');
    }
    function checked(file) {
        const { digest:expected,...payload } = read(file);
        assert.equal(digest(payload),expected,'evidence digest mismatch');
        return { ...payload,digest:expected };
    }
    function write(file, record, {exclusive=false}={}) {
        const temp = file + '.' + process.pid + '.tmp';
        try {
            fs.writeFileSync(temp,JSON.stringify(record,(_, value) =>
                typeof value === 'bigint' ? JSON.rawJSON(String(value)) : value)+'\n');
            if (exclusive) fs.linkSync(temp,file);
            else fs.renameSync(temp,file);
        } finally {
            fs.rmSync(temp,{force:true});
        }
    }
    return {digest,checked,write,read};
}

async function verifyDirectory(folder) {
    const { digest, checked, write } = await evidenceIO();
    const block = checked(path.join(folder,'block.json'));
    const plan = checked(path.join(folder,'plan.json'));
    assert.deepEqual(plan.boundary,block.boundary,'plan is pinned to a different block');
    const directory = path.join(folder,'observations');
    const roots = {};
    const failures = {};
    const evidence = {};
    const targets = {...plan.wallet_tips,[MASTER_ACCOUNT]:plan.master_tip};
    for (const name of (fs.existsSync(directory)?fs.readdirSync(directory).sort():[])) {
        const account = name.replace('_',':');
        assert(ACCOUNT.test(account) && targets[account], 'invalid observation account');
        const child = path.join(directory,name);
        const records = fs.readdirSync(child).sort();
        assert(records.length > 0, 'empty account observation archive');
        let head = null;
        for (let index = 0; index < records.length; index++) {
            const file = records[index];
            assert.equal(file,`state-${String(index).padStart(8,'0')}.json`,'observation sequence gap');
            const record = checked(path.join(child,file));
            assert(record.version === 1 && record.sequence === index && record.previous_digest === (head?.digest ?? null) &&
                   record.account === account && record.plan_digest === plan.digest, 'observation lineage differs');
            head = record;
        }
        evidence[account] = head.digest;
        try {
            roots[account] = verifyAccountProof(head.raw,plan.boundary,account,targets[account]);
        } catch (error) {
            failures[account] = String(error.message).slice(0,180);
        }
    }
    const payload = {
        version:1, boundary:plan.boundary, plan_digest:plan.digest, block_digest:block.digest,
        observation_heads_digest:digest(evidence),
        verified_wallets:Object.keys(roots).filter(w => w !== MASTER_ACCOUNT).length,
        master_proof_verified:MASTER_ACCOUNT in roots, verified_state_digest:digest(roots),
        failures, scope:'Merkle path to the provider-corroborated master root; validator signatures not checked',
    };
    const status = {...payload,digest:digest(payload)};
    write(path.join(folder,'merkle-status.json'),status);
    return status;
}

async function main() {
    const directory = process.argv[2];
    assert(directory,'usage: verify_boundary_proofs.cjs EVIDENCE_ROOT');
    const entries = fs.readdirSync(directory).filter(name => /^\d+$/.test(name)).sort();
    assert(entries.length > 0,'no pinned evidence directories');
    for (const entry of entries) {
        console.log(JSON.stringify(await verifyDirectory(path.join(directory,entry))));
    }
}

if (require.main === module) {
    main().catch(error => {
        console.error(error);
        process.exitCode = 1;
    });
}
module.exports = {
    verifyAccountProof, verifyDirectory, MASTER_ACCOUNT,
    blockId, readBoc, unwrap, merkleRoot, checkBlockRoot, checkStateUpdate, checkShardHashes, masterBlockExtra,
    verifyShardPrestate, evidenceIO,
};
