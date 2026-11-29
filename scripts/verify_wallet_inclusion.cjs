/* Authenticate replayed transactions through masterchain and shard block links. */
const assert = require('node:assert/strict');
const { createRequire } = require('node:module');
const path = require('node:path');
const { blockId, checkBlockRoot, checkShardHashes, merkleRoot, masterBlockExtra, evidenceIO } =
    require('./verify_boundary_proofs.cjs');
const { verifyArchive } = require('./verify_boundary_finality.cjs');
const { replay } = require('./replay_wallet_intermediate.cjs');
const localRequire = createRequire(path.join(__dirname,'../tools/ton-proof/package.json'));
const { Address, Dictionary, loadShardIdent } = localRequire('@ton/core');

function skipCurrency(slice) {
    slice.loadCoins();
    if (slice.loadBit()) slice.loadRef();
}

function shardPredecessor(root, block) {
    checkBlockRoot(root,block);
    const info = root.refs[0].beginParse();
    assert.equal(info.loadUint(32),0x9bc7a987,'invalid block info tag');
    info.skip(32); // Version.
    const flags = info.loadUint(8);
    assert(flags & 0x80,'predecessor source is not a shard block');
    if (flags & 0x50) return null; // Split or merge has different predecessor topology.
    assert(info.loadUint(8) <= 1,'unsupported block info flags');
    assert.equal(info.loadUint(32),block.seqno,'predecessor source sequence differs');
    info.skip(32); // Vertical sequence number.
    const ident = loadShardIdent(info);
    assert(ident.shardPrefixBits <= 60,'unsupported shard prefix');
    const tag = ident.shardPrefix | (1n << BigInt(63-ident.shardPrefixBits));
    assert.equal(tag.toString(16).padStart(16,'0'),block.shard,'predecessor source shard differs');
    assert.equal(ident.workchainId,block.workchain,'predecessor source workchain differs');
    assert.equal(info.remainingRefs,2+(flags & 1),'invalid shard block info references');
    info.loadRef(); // Master reference.
    const prev = info.loadRef().beginParse();
    prev.skip(64); // End LT.
    const result = {workchain:block.workchain,shard:block.shard,seqno:prev.loadUint(32),
        root_hash:prev.loadBuffer(32).toString('hex'),file_hash:prev.loadBuffer(32).toString('hex')};
    prev.endParse();
    blockId(result);
    assert.equal(result.seqno,block.seqno-1,'shard predecessor sequence is not adjacent');
    return result;
}

function verifyShardLink(shard, master, shardProof) {
    assert(master.workchain === -1 && master.shard === '8000000000000000','invalid masterchain block');
    assert.deepEqual(blockId(shardProof.masterchain_id),blockId(master),'shard proof master block differs');
    assert(Array.isArray(shardProof.links) && shardProof.links.length > 0,'missing shard descriptor link');
    assert.deepEqual(blockId(shardProof.links.at(-1).id),blockId(shard),'target shard block differs');
    const link = shardProof.links[0];
    blockId(link.id);
    assert.equal(link.id.workchain,shard.workchain,'shard descriptor workchain differs');
    const masterRoot = merkleRoot(link.proof);
    checkBlockRoot(masterRoot,master);
    const extra = masterBlockExtra(masterRoot);
    extra.skip(1); // Key-block flag precedes ShardHashes.
    const shardTag = BigInt('0x'+link.id.shard);
    const depth = 64-(shardTag & -shardTag).toString(2).length;
    checkShardHashes(extra,link.id,depth);
    let current = link.id;
    for (const step of shardProof.links.slice(1)) {
        const predecessor = shardPredecessor(merkleRoot(step.proof),current);
        assert(predecessor,'shard split or merge predecessor is unsupported');
        assert.deepEqual(blockId(step.id),blockId(predecessor),'shard predecessor identity differs');
        current = predecessor;
    }
}

function shardAccounts(shardRoot) {
    const extras = shardRoot.refs[3];
    assert.equal(extras.beginParse().loadUint(32),0x4a33f6fd,'invalid shard block extra');
    return Dictionary.load(Dictionary.Keys.BigUint(256),{parse(slice) {
        skipCurrency(slice);
        return slice;
    }},extras.refs[2]);
}

function walletTransactions(accounts, address, workchain) {
    const wallet = Address.parseRaw(address);
    assert.equal(wallet.workChain,workchain,'wallet workchain differs');
    const accountId = BigInt('0x'+wallet.hash.toString('hex'));
    const account = accounts.get(accountId);
    if (!account) return null;
    // The same account block can serve a plan and multiple readers.
    const cursor = account.clone();
    assert(cursor.loadUint(4) === 5 && cursor.loadUintBig(256) === accountId,'proved AccountBlock identity differs');
    return Dictionary.loadDirect(Dictionary.Keys.BigUint(64),{parse(slice) {
        skipCurrency(slice);
        return slice.loadRef();
    }},cursor);
}

function verifyInclusion(evidence, master, shardProof, transactionProof) {
    const shard = {...evidence.block,workchain:evidence.block.workchain_id};
    verifyShardLink(shard,master,shardProof);
    assert.deepEqual(blockId(transactionProof.id),blockId(shard),'transaction proof shard block differs');
    const shardRoot = merkleRoot(transactionProof.proof);
    checkBlockRoot(shardRoot,shard);
    const transactions = walletTransactions(shardAccounts(shardRoot),evidence.wallet,shard.workchain);
    assert(transactions,'wallet is absent from shard proof');
    assert(Array.isArray(evidence.transactions) && evidence.transactions.length > 0,'missing replay transactions');
    const ids = [];
    for (const {row} of evidence.transactions) {
        assert.equal(row.mc_seqno,master.seqno,'replayed transaction master sequence differs');
        const tx = transactions.get(BigInt(row.lt));
        assert(tx,'transaction LT is absent from shard proof');
        assert.equal(tx.hash(0).toString('hex'),row.tx,'proved transaction hash differs');
        ids.push(row.tx);
    }
    return {master_seqno:master.seqno,shard_seqno:shard.seqno,transactions:ids};
}

async function main(folder, input, shardFile, transactionFile) {
    const {checked,digest,read} = await evidenceIO();
    const finality = await verifyArchive(folder);
    const evidence = checked(input);
    const shardProof = read(shardFile);
    const result = verifyInclusion(evidence,finality.boundary,shardProof,read(transactionFile));
    const states = await replay(evidence);
    const payload = {version:1,...result,wallet:evidence.wallet,source_digest:evidence.digest,
        finality_status_digest:finality.digest,intermediate_replay_digest:digest(states),
        scope:shardProof.links.length === 1 ?
            'transactions and reconstructed states authenticated from the corroborated key checkpoint through the direct shard descriptor' :
            'transactions and reconstructed states authenticated from the corroborated key checkpoint through the shard predecessor chain'};
    console.log(JSON.stringify({...payload,digest:digest(payload)}));
}

if (require.main === module) {
    const inputs = process.argv.slice(2);
    assert.equal(inputs.length,4,'usage: verify_wallet_inclusion.cjs MASTER_ARCHIVE REPLAY_JSON SHARD_PROOF_JSON TX_PROOF_JSON');
    main(...inputs).catch(error => {console.error(error);process.exitCode = 1;});
}

module.exports = { verifyInclusion, verifyShardLink, shardPredecessor, shardAccounts, walletTransactions };
