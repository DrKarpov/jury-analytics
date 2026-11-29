/* Reconstruct a JURY account BOC and accept it only at the authenticated state hash. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {createRequire} = require('node:module');
const {verifyArchive} = require('./verify_boundary_finality.cjs');
const {evidenceIO, readBoc, verifyAccountProof, MASTER_ACCOUNT} = require('./verify_boundary_proofs.cjs');
const localRequire = createRequire(path.join(__dirname,'../tools/ton-proof/package.json'));
const {Cell, Dictionary, beginCell, loadAccount, loadTransaction, storeAccount, storeAccountStorage} = localRequire('@ton/core');

const WALLET_CODE = '4b8b6932a0f8207b9e6c63a23418141cdb08cd95caec88007b0559d57b168835';
const STATUS = {active:'active', uninitialized:'uninit', frozen:'frozen', 'non-existing':'nonexist'};
const ZERO = '0'.repeat(64);
const hex = cell => cell.hash(0).toString('hex');
const uintHash = hash => BigInt('0x'+hash);

function storageStats(storage) {
    const seen = new Map();
    let bits = storage.bits.length;
    function visit(cell) {
        assert(!cell.isExotic,'unsupported exotic account storage cell');
        const key = uintHash(hex(cell));
        if (seen.has(key)) {
            seen.set(key,seen.get(key)+1n);
            return;
        }
        seen.set(key,1n);
        bits += cell.bits.length;
        for (const ref of cell.refs) visit(ref);
    }
    for (const ref of storage.refs) visit(ref);
    // TON AccountStorageStat stores a 32-bit reference count and 2-bit Merkle depth.
    const words = Dictionary.empty(Dictionary.Keys.BigUint(256),Dictionary.Values.BigUint(34));
    for (const [key,count] of seen) words.set(key,count<<2n);
    const dict = beginCell().storeDictDirect(words).endCell();
    return {used:{cells:BigInt(seen.size+1),bits:BigInt(bits)},storageExtra:{dictHash:uintHash(hex(dict))}};
}

function template(raw, boundary, wallet, tip) {
    verifyAccountProof(raw,boundary,wallet,tip);
    const slice = Cell.fromHex(raw.state).beginParse();
    assert(slice.loadBit(),'account absent at the boundary');
    const account = loadAccount(slice);
    slice.endParse();
    const storage = account.storage.state;
    assert(account.addr.toRawString() === wallet && storage.type === 'active' &&
        storage.state.code && hex(storage.state.code) === WALLET_CODE,'unsupported JURY wallet state');
    const data = storage.state.data.beginParse();
    data.loadCoins();
    const suffix = data.clone();
    data.loadAddress(); // Owner.
    assert.equal(data.loadAddress().toRawString(),MASTER_ACCOUNT,'wrong JURY master');
    return {account,suffix};
}

function reconstruct(template, transaction, row, nativeBalance) {
    if (transaction.endStatus !== 'active' || transaction.description.type !== 'generic') return null;
    const {account,suffix} = template;
    const data = beginCell().storeCoins(BigInt(row.balance_after)).storeSlice(suffix.clone()).endCell();
    const storage = {lastTransLt:transaction.lt+1n+BigInt(transaction.outMessagesCount),
        balance:{coins:BigInt(nativeBalance)},state:{type:'active',state:{...account.storage.state.state,data}}};
    const fields = storageStats(beginCell().store(storeAccountStorage(storage)).endCell());
    for (const storageExtra of [fields.storageExtra,null]) {
        const state = beginCell().storeBit(true).store(storeAccount({...account,storage,
            storageStats:{...fields,storageExtra,lastPaid:transaction.now,duePayment:null}})).endCell();
        if (state.hash(0).equals(transaction.stateUpdate.newHash)) return state;
    }
    return null;
}

function verifyPage(model, rows, page, cursor) {
    assert(Array.isArray(page) && page.length > 0 && page.length <= 100,'invalid account page size');
    let next = cursor;
    const recovered = [];
    const unresolved = [];
    let exact = 0;
    for (const input of page) {
        const [root,...rest] = readBoc(input.raw);
        assert(!rest.length && !root.isExotic && hex(root) === next.tx,'page breaks the authenticated account chain');
        const tx = loadTransaction(root.beginParse());
        const row = rows.get(next.tx);
        assert(row && tx.address === uintHash(model.account.addr.hash.toString('hex')) &&
            tx.lt === BigInt(next.lt) && tx.lt === BigInt(row.lt) && tx.now === row.time,
            'authenticated transaction account, LT or time differs from history');
        assert.equal(tx.stateUpdate.newHash.toString('hex'),next.state,'post-state breaks the account chain');
        assert(tx.stateUpdate.newHash.toString('hex') === row.state_after &&
            tx.stateUpdate.oldHash.toString('hex') === row.state_before &&
            STATUS[tx.oldStatus] === row.before && STATUS[tx.endStatus] === row.after,'transaction states differ from history');
        const previous = tx.prevTransactionHash.toString(16).padStart(64,'0');
        assert(previous === (row.previous_tx ?? ZERO) && tx.prevTransactionLt === BigInt(row.previous_lt) &&
            tx.prevTransactionLt < tx.lt,'authenticated predecessor differs from history');
        const text = String(input.end_balance);
        const balance = /^\d{1,37}$/.test(text) ? BigInt(text) : -1n;
        const state = balance >= 0n && balance < (1n<<120n) ? reconstruct(model,tx,row,balance) : null;
        exact += Number(state !== null);
        if (row.target) (state ? recovered : unresolved).push(row.tx);
        next = {tx:previous,lt:String(tx.prevTransactionLt),state:row.state_before};
    }
    return {next,transactions:page.length,exact,recovered,unresolved};
}

async function main([folder, planFile, pageFile, priorFile]) {
    assert(folder && planFile && pageFile,'usage: reconstruct_wallet_code.cjs BOUNDARY PLAN PAGE [PRIOR_REPORT]');
    const {checked,digest} = await evidenceIO();
    const plan = checked(planFile);
    const boundaryPlan = checked(path.join(folder,'plan.json'));
    const signed = await verifyArchive(folder);
    assert.deepEqual(signed.boundary,boundaryPlan.boundary,'boundary plan differs from finality proof');
    assert(plan.version === 1 && plan.boundary_digest === boundaryPlan.digest,'wallet plan belongs to another boundary');
    const tip = boundaryPlan.wallet_tips[plan.wallet];
    assert(tip,'wallet absent from the boundary plan');
    const dir = path.join(folder,'observations',plan.wallet.replace(':','_'));
    const file = fs.readdirSync(dir).filter(name => /^state-\d{8}\.json$/.test(name)).sort().at(-1);
    const evidence = checked(path.join(dir,file));
    assert(evidence.account === plan.wallet && evidence.plan_digest === boundaryPlan.digest,'wallet observation differs from plan');
    const model = template(evidence.raw,signed.boundary,plan.wallet,tip);
    const prior = priorFile ? checked(priorFile) : null;
    const page = checked(pageFile);
    assert(page.version === 1 && page.plan_digest === plan.digest &&
        (!prior || prior.plan_digest === plan.digest) && page.previous_digest === (prior?.digest ?? null),
        'wallet page or prior report belongs to another plan');
    assert(!prior || prior.finality_digest === signed.digest && prior.observation_digest === evidence.digest &&
        prior.code_hash === WALLET_CODE,'prior report belongs to another boundary proof');
    const cursor = prior?.next ?? {tx:tip.tx,lt:tip.lt,state:tip.state_after};
    const rows = new Map(plan.rows.map(row => [row.tx,row]));
    const result = verifyPage(model,rows,page.transactions,cursor);
    const payload = {version:1,plan_digest:plan.digest,page_digest:page.digest,previous_digest:page.previous_digest,
        observation_digest:evidence.digest,finality_digest:signed.digest,code_hash:WALLET_CODE,...result};
    console.log(JSON.stringify({...payload,digest:digest(payload)}));
}

if (require.main === module) main(process.argv.slice(2)).catch(error => {
    console.error(error);
    process.exitCode = 1;
});

module.exports = {template,verifyPage,storageStats};
