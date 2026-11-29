/* Replay transaction inclusion using archival BOCs and validator signatures. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const { createRequire } = require('node:module');
const path = require('node:path');
const { blockId, evidenceIO, merkleRoot } = require('./verify_boundary_proofs.cjs');
const { verifyArchive, masterHeader, tonlibBlockId, readTonlibBlock,
    verifySignedMasterBoc } = require('./verify_boundary_finality.cjs');
const { verifyShardLink, shardAccounts, walletTransactions } = require('./verify_wallet_inclusion.cjs');
const { Address,Dictionary,loadMessage,loadTransaction } =
    createRequire(path.join(__dirname,'../tools/ton-proof/package.json'))('@ton/core');
const STATUS = {active:'active',uninitialized:'uninit',frozen:'frozen','non-existing':'nonexist'};
const TOKEN_OPS = new Set([0x178d4519,0x0f8a7ea5,0x595f07bc,0x7bdd97de]);

function message(cell) {
    if (!cell) return null;
    const {info,body} = loadMessage(cell.beginParse());
    const payload = body.beginParse();
    const opcode = payload.remainingBits >= 32 ? payload.loadUint(32) : null;
    const token = TOKEN_OPS.has(opcode);
    if (token) payload.skip(64); // Jetton message query_id precedes amount.
    return {hash:cell.hash(0).toString('hex'),source:info.src instanceof Address ? info.src.toRawString() : null,
        destination:info.dest instanceof Address ? info.dest.toRawString() : null,bounced:info.bounced ?? null,
        token_opcode:token ? `0x${opcode.toString(16).padStart(8,'0')}` : null,
        amount_raw:token ? payload.loadCoins().toString() : null};
}

function inspectMaster(raw) {
    const {block,root} = readTonlibBlock(raw);
    const {key,prevKey,time} = masterHeader(root,block);
    return {seqno:block.seqno,key,previous_key:prevKey,time};
}

function verifyShard(master, raw, proof, targets) {
    const {block,root} = readTonlibBlock(raw);
    assert.equal(proof['@type'],'blocks.shardBlockProof','invalid Tonlib shard proof');
    assert.deepEqual(blockId(tonlibBlockId(proof.from)),blockId(master),'shard proof start differs');
    assert.deepEqual(proof.mc_proof,[],'unexpected extra masterchain proof');
    verifyShardLink(block,master,{masterchain_id:tonlibBlockId(proof.mc_id),links:proof.links.map(link => {
        assert.equal(link['@type'],'blocks.shardBlockLink','invalid Tonlib shard link');
        return {id:tonlibBlockId(link.id),proof:Buffer.from(link.proof,'base64').toString('hex')};
    })});
    assert(Array.isArray(targets) && targets.length > 0,'empty transaction targets');
    const accounts = shardAccounts(root);
    const indexed = new Map();
    const transactions = [];
    const seen = new Set();
    for (const {wallet,lt,tx} of targets) {
        assert(typeof lt === 'string' && /^[1-9]\d{0,19}$/.test(lt),'invalid transaction LT');
        assert(!seen.has(tx) && /^[0-9a-f]{64}$/.test(tx),'invalid or duplicate transaction hash');
        seen.add(tx);
        if (!indexed.has(wallet)) indexed.set(wallet,walletTransactions(accounts,wallet,block.workchain));
        const cell = indexed.get(wallet)?.get(BigInt(lt));
        assert(cell,'wallet transaction is absent from the shard BOC');
        assert.equal(cell.hash(0).toString('hex'),tx,'wallet transaction hash differs');
        const transaction = loadTransaction(cell.beginParse());
        const account = Address.parseRaw(wallet);
        assert(transaction.lt === BigInt(lt) && transaction.address === BigInt('0x'+account.hash.toString('hex')),
            'transaction cell identity differs from the block dictionary');
        assert(transaction.prevTransactionLt < transaction.lt,'invalid previous transaction LT');
        const {description} = transaction;
        assert.equal(description.type,'generic','unsupported counterpart transaction description');
        const messages = cell.refs[0].beginParse();
        const inbound = message(messages.loadMaybeRef());
        const outbound = messages.loadDict(Dictionary.Keys.Uint(15),Dictionary.Values.Cell());
        messages.endParse();
        assert.equal(outbound.size,transaction.outMessagesCount,'wrong outgoing message count');
        transactions.push({wallet,lt,tx,previous_lt:transaction.prevTransactionLt.toString(),
            previous_tx:transaction.prevTransactionLt === 0n ? null : transaction.prevTransactionHash.toString(16).padStart(64,'0'),
            state_before:transaction.stateUpdate.oldHash.toString('hex'),state_after:transaction.stateUpdate.newHash.toString('hex'),
            time:transaction.now,before:STATUS[transaction.oldStatus],after:STATUS[transaction.endStatus],
            aborted:description.aborted,alternate_success:!description.aborted && description.computePhase.type === 'vm' &&
                description.computePhase.success && (description.actionPhase?.success ?? true),
            in:inbound,out:outbound.values().map(message).sort((a,b)=>a.hash.localeCompare(b.hash))});
    }
    return {block,transactions};
}

async function verifyDirectory(anchor, directory) {
    const {checked,digest,read} = await evidenceIO();
    const historical = await verifyArchive(anchor);
    const saved = checked(path.join(anchor,'finality.json'));
    assert.equal(saved.digest,historical.finality_digest,'historical finality evidence changed');
    const first = saved.raw.steps[0];
    const forward = first.lite_server_block_link_forward;
    const proof = forward?.from?.seqno > 0 ? forward.config_proof : first.lite_server_block_link_back.proof;
    const checkpoint = historical.checkpoint;
    const masters = new Map([[checkpoint.seqno,{block:checkpoint,header:{root:merkleRoot(proof)}}]]);
    function verifyMaster(seqno) {
        assert(Number.isInteger(seqno) && seqno >= checkpoint.seqno,'master block precedes the checkpoint');
        if (masters.has(seqno)) return masters.get(seqno);
        const raw = read(path.join(directory,`${seqno}-getBlock.json`));
        const inspected = inspectMaster(raw);
        assert(inspected.seqno === seqno && inspected.previous_key < seqno,'master block or key sequence differs');
        const previous = verifyMaster(inspected.previous_key);
        const signed = verifySignedMasterBoc(previous.block,previous.header.root,raw,
            read(path.join(directory,`${seqno}-getMasterchainBlockSignatures.json`)));
        masters.set(seqno,signed);
        return signed;
    }
    const groups = [];
    const seen = new Set();
    for (const name of fs.readdirSync(directory).filter(name=>/^\d+-[0-9a-f]{16}-\d+-route\.json$/.test(name)).sort()) {
        const route = read(path.join(directory,name));
        assert.equal(name,`${route.shard}-route.json`,'route filename differs');
        const master = verifyMaster(route.master).block;
        const verified = verifyShard(master,read(path.join(directory,`${route.shard}-getBlock.json`)),
            read(path.join(directory,`${route.shard}-getShardBlockProof.json`)),route.transactions);
        const {workchain,shard,seqno} = verified.block;
        assert.equal(route.shard,`${workchain}-${shard}-${seqno}`,'route and proved shard differ');
        for (const {tx} of verified.transactions) {
            assert(!seen.has(tx),'transaction repeated across proved blocks');
            seen.add(tx);
        }
        groups.push({master,...verified});
    }
    assert(groups.length > 0,'no complete block groups');
    const result = {version:1,scope:'validator finality and transaction inclusion anchored at a corroborated key block',
        checkpoint,anchor_digest:historical.digest,verified_transactions:seen.size,verified_shards:groups.length,
        verified_master_blocks:masters.size-1,groups};
    return {...result,digest:digest(result)};
}

if (require.main === module) {
    (async () => {
        const [anchor,directory,format] = process.argv.slice(2);
        const {read,write} = await evidenceIO();
        if (anchor === '--master-header' && directory) {
            console.log(JSON.stringify(inspectMaster(read(directory))));
            return;
        }
        assert(anchor && directory,'usage: verify_signed_block_transactions.cjs FINALITY_DIRECTORY BLOCK_ARCHIVE');
        const report = await verifyDirectory(anchor,directory);
        if (format === '--proof-json') {
            console.log(JSON.stringify(report));
            return;
        }
        write(path.join(directory,'verified-inclusion.json'),report);
        const {groups,...summary} = report;
        console.log(JSON.stringify(summary));
    })().catch(error=>{console.error(error);process.exitCode=1;});
}

module.exports = { verifyDirectory,verifyShard };
