/* Reconstruct intermediate JURY states from exact transaction BOCs in one shard block. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { createRequire } = require('node:module');
const { blockId, evidenceIO, MASTER_ACCOUNT } = require('./verify_boundary_proofs.cjs');
const localRequire = createRequire(path.join(__dirname,'../tools/ton-proof/package.json'));
const { Address, Cell, beginCell, loadShardAccount, loadTransaction } = localRequire('@ton/core');
const { Executor } = localRequire('@ton/sandbox');
const WALLET_CODE = '4b8b6932a0f8207b9e6c63a23418141cdb08cd95caec88007b0559d57b168835';
const HASH = /^[0-9a-f]{64}$/;
const EMPTY_HASH = '0'.repeat(64);
const STATUS = {active:'active', uninitialized:'uninit', frozen:'frozen', 'non-existing':'nonexist'};

function hex(cell) {
    return cell.hash(0).toString('hex');
}

function inspect(record, wallet, block, masterSeqno) {
    assert.deepEqual(record.shard_block,{workchain:block.workchain,shard:block.shard,seqno:block.seqno},
        'transaction shard block differs');
    const { row } = record;
    assert(row.mc_seqno === masterSeqno && row.time === block.time,'transaction block context differs');
    const cell = Cell.fromBase64(record.boc);
    assert.equal(hex(cell),row.tx,'transaction BOC hash differs');
    const tx = loadTransaction(cell.beginParse());
    assert.equal(tx.description.type,'generic','unsupported transaction description');
    assert(tx.address === BigInt('0x'+wallet.hash.toString('hex')) && tx.lt === BigInt(row.lt) && tx.now === row.time,
        'transaction account, LT or time differs');
    assert(STATUS[tx.oldStatus] === row.before && STATUS[tx.endStatus] === row.after,'transaction state status differs');
    assert(tx.stateUpdate.oldHash.toString('hex') === row.state_before &&
        tx.stateUpdate.newHash.toString('hex') === row.state_after,'saved state update differs');
    const predecessor = tx.prevTransactionHash.toString(16).padStart(64,'0');
    assert(predecessor === (row.previous_tx ?? EMPTY_HASH) && tx.prevTransactionLt === BigInt(row.previous_lt),
        'saved predecessor differs');
    const message = cell.refs[0].beginParse().loadMaybeRef();
    assert(message && row.in && hex(message) === row.in.hash,'saved incoming message differs');
    return {row,tx,message,predecessor};
}

function inspectState(encoded, expected, wallet) {
    const state = Cell.fromBase64(encoded);
    const account = loadShardAccount(state.beginParse());
    const { row, tx } = expected;
    const cell = state.refs[0];
    assert.equal(hex(cell),row.state_after,'emulated account state differs');
    assert(account.lastTransactionHash === BigInt('0x'+row.tx) && account.lastTransactionLt === tx.lt,
        'emulated account transaction tip differs');
    assert(!account.account || account.account.addr.equals(wallet),'emulated account address differs');
    const storage = account.account?.storage.state;
    assert.equal(storage?.type ?? 'nonexist',row.after,'emulated account status differs');
    const initial = storage?.type === 'active' ? storage.state : null;
    const code = initial?.code ? hex(initial.code) : null;
    if (row.code_after != null) assert.equal(code,row.code_after,'emulated historical code differs');
    let owner = null;
    if (code === WALLET_CODE) {
        const data = initial.data.beginParse();
        data.loadCoins();
        owner = data.loadAddress().toRawString();
        assert.equal(data.loadAddress().toRawString(),MASTER_ACCOUNT,'emulated wallet master differs');
    }
    return {state, trans:{tx:row.tx,lt:String(tx.lt),state_after:row.state_after,code_after:code,owner,
        account_boc:cell.toBoc().toString('base64')}};
}

async function replay(evidence, executor) {
    assert.equal(evidence.version,1,'unsupported intermediate evidence version');
    assert(Array.isArray(evidence.transactions) && evidence.transactions.length > 0,'empty transaction sequence');
    const wallet = Address.parseRaw(evidence.wallet);
    const rawBlock = evidence.block;
    const block = {workchain:rawBlock.workchain_id,shard:rawBlock.shard,seqno:rawBlock.seqno,
        root_hash:rawBlock.root_hash,file_hash:rawBlock.file_hash,time:rawBlock.gen_utime};
    blockId(block);
    assert(block.workchain === wallet.workChain && Number.isSafeInteger(block.time) && block.time > 0,
        'invalid shard block context');
    assert(typeof rawBlock.rand_seed === 'string' && HASH.test(rawBlock.rand_seed),'invalid shard random seed');
    const masterSeqno = evidence.transactions[0].row.mc_seqno;
    assert(Number.isSafeInteger(masterSeqno) && Number.isSafeInteger(evidence.config_master_seqno) &&
        evidence.config_master_seqno > 0 && evidence.config_master_seqno <= masterSeqno,'invalid config source sequence');
    Cell.fromBase64(evidence.config); // Ensure the executor receives a single configuration cell.
    const transactions = evidence.transactions.map(record => inspect(record,wallet,block,masterSeqno));
    if (evidence.target_tx !== undefined) {
        assert.equal(transactions.at(-1).row.tx,evidence.target_tx,'requested replay transaction differs');
    }
    const first = transactions[0];
    if (evidence.initial_account_boc == null) {
        assert(first.row.before === 'nonexist' && first.predecessor === EMPTY_HASH && first.tx.prevTransactionLt === 0n,
            'missing initial account BOC');
    }
    const initialAccount = evidence.initial_account_boc == null ? beginCell().storeBit(false).endCell() :
        Cell.fromBase64(evidence.initial_account_boc);
    assert.equal(hex(initialAccount),first.row.state_before,'initial account prestate hash differs');
    let state = beginCell().storeRef(initialAccount).storeUint(first.tx.prevTransactionHash,256)
        .storeUint(first.tx.prevTransactionLt,64).endCell();
    const seed = Buffer.from(rawBlock.rand_seed,'hex');
    const tvm = executor ?? await Executor.create();
    const states = [];
    let previous = null;
    for (const entry of transactions) {
        if (previous) {
            assert(entry.predecessor === previous.row.tx && entry.tx.prevTransactionLt === previous.tx.lt &&
                entry.tx.lt > previous.tx.lt,'discontinuous account transaction sequence');
        }
        assert.equal(hex(state.refs[0]),entry.row.state_before,'account prestate hash differs');
        const response = await tvm.runTransaction({config:evidence.config,libs:null,verbosity:'short',
            shardAccount:state.toBoc().toString('base64'),message:entry.message,now:entry.tx.now,lt:entry.tx.lt,
            randomSeed:seed,ignoreChksig:false,debugEnabled:false});
        assert(response.result.success,`TVM replay failed for ${entry.row.tx}: ${response.result.error}`);
        const computed = Cell.fromBase64(response.result.transaction);
        assert.equal(hex(computed),entry.row.tx,'emulated transaction hash differs');
        const result = inspectState(response.result.shardAccount,entry,wallet);
        states.push(result.trans);
        previous = entry;
        state = result.state;
    }
    return {version:1,wallet:evidence.wallet,shard_block:block,master_seqno:masterSeqno,
        config_master_seqno:evidence.config_master_seqno,states,
        scope:'exact transaction and account hashes relative to supplied independently compared history rows'};
}

async function replayArchive(directory) {
    const {checked,digest} = await evidenceIO();
    const files = fs.readdirSync(directory).filter(name => /^-?\d+_[0-9a-f]{64}\.json$/.test(name)).sort();
    const tvm = await Executor.create();
    const heads = {};
    let masterDigest = null;
    let verifiedStates = 0;
    for (const name of files) {
        const record = checked(path.join(directory,name));
        assert(record.version === 1 && typeof record.master_digest === 'string' && HASH.test(record.master_digest),
            'invalid archived wallet evidence');
        masterDigest ??= record.master_digest;
        assert.equal(record.master_digest,masterDigest,'archived wallet master checkpoint differs');
        const {digest:evidenceDigest,...evidence} = record.evidence;
        assert.equal(digest(evidence),evidenceDigest,'archived input digest differs');
        assert.equal(evidence.wallet.replace(':','_')+'.json',name,'archived wallet identity differs');
        const result = await replay(evidence,tvm);
        assert.deepEqual(result,record.replay,`archived intermediate replay differs for ${evidence.wallet}`);
        heads[evidence.wallet] = record.digest;
        verifiedStates += result.states.length;
    }
    const summary = {version:1,master_digest:masterDigest,verified_wallets:files.length,
        verified_states:verifiedStates,archive_heads_digest:digest(heads)};
    return {...summary,digest:digest(summary)};
}

if (require.main === module) {
    const file = process.argv[2];
    assert(file,'usage: replay_wallet_intermediate.cjs EVIDENCE_JSON_OR_ARCHIVE');
    const result = fs.statSync(file).isDirectory() ? replayArchive(file) :
        evidenceIO().then(({checked}) => replay(checked(file)));
    result.then(report => console.log(JSON.stringify(report))).catch(error => {
        console.error(error);
        process.exitCode = 1;
    });
}

module.exports = { replay, replayArchive };
