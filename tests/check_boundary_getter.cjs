// Independent historical getter cross-check using the pinned TON proof tools.
const fs = require('node:fs');
const path = require('node:path');
const zlib = require('node:zlib');
const assert = require('node:assert/strict');
const { createRequire } = require('node:module');
const { evidenceIO, MASTER_ACCOUNT } = require('../scripts/verify_boundary_proofs.cjs');
const localRequire = createRequire(path.join(__dirname,'../tools/ton-proof/package.json'));
const { Cell, loadAccount, TupleBuilder } = localRequire('@ton/core');
const { Blockchain } = localRequire('@ton/sandbox');

async function dataset(input) {
    if (fs.statSync(input).isFile()) {
        const fixture = JSON.parse(zlib.gunzipSync(fs.readFileSync(input)));
        return {time:fixture.block.gen_utime,walletCount:fixture.samples.length,cases:[
            {...fixture.master,wallet:MASTER_ACCOUNT,expected:2000000000000000n},
            ...fixture.samples.map(entry => ({...entry,expected:BigInt(entry.expected)})),
        ]};
    }
    const { checked } = await evidenceIO();
    const plan = checked(path.join(input,'plan.json'));
    const tips = {[MASTER_ACCOUNT]:plan.master_tip,...plan.wallet_tips};
    const cases = [];
    for (const [wallet,row] of Object.entries(tips)) {
        const directory = path.join(input,'observations',wallet.replace(':','_'));
        if (!fs.existsSync(directory)) continue;
        const head = fs.readdirSync(directory).filter(name => /^state-\d{8}\.json$/.test(name)).sort().at(-1);
        if (!head) continue;
        const record = checked(path.join(directory,head));
        assert(record.account === wallet && record.plan_digest === plan.digest,'archive observation identity differs');
        const expected = BigInt(wallet === MASTER_ACCOUNT ? plan.master_distributions_raw : plan.wallet_balances[wallet]);
        cases.push({wallet,row,raw:record.raw,expected});
    }
    return {time:plan.boundary.time,walletCount:Object.keys(plan.wallet_tips).length,cases};
}

async function main() {
    const input = process.argv[2];
    assert(input,'usage: check_boundary_getter.cjs FIXTURE_OR_BOUNDARY_DIRECTORY');
    const {time,walletCount,cases} = await dataset(input);
    const chain = await Blockchain.create();
    chain.now = time;
    let verified = 0;
    let zero = 0;
    let sum = 0n;
    let supply = null;
    let masterAddress = null;
    for (const entry of cases) {
        const [state] = Cell.fromBoc(Buffer.from(entry.raw.state, 'hex'));
        const slice = state.beginParse();
        assert.equal(slice.loadBit(), true);
        const account = loadAccount(slice);
        slice.endParse();
        assert.equal(account.addr.toRawString(),entry.wallet);
        assert.equal(state.hash(0).toString('hex'),entry.row.state_after);
        assert.equal(account.storage.state.state.code.hash(0).toString('hex'),entry.row.code_after);
        await chain.setShardAccount(account.addr, {account, lastTransactionHash:0n, lastTransactionLt:0n});
        const isMaster = entry.wallet === MASTER_ACCOUNT;
        const method = isMaster ? 'get_jetton_data' : 'get_wallet_data';
        const data = await chain.runGetMethod(account.addr,method);
        const amount = data.stackReader.readBigNumber();
        assert.equal(amount,entry.expected,`ledger and TVM getter differ for ${entry.wallet}`);
        if (isMaster) {
            supply = amount;
            masterAddress = account.addr;
        }
        else {
            const owner = data.stackReader.readAddress();
            assert.equal(data.stackReader.readAddress().toRawString(),MASTER_ACCOUNT);
            assert(masterAddress,'the master BOC is required for wallet address verification');
            const input = new TupleBuilder();
            input.writeAddress(owner);
            const derived = await chain.runGetMethod(masterAddress,'get_wallet_address',input.build());
            assert(derived.stackReader.readAddress().equals(account.addr),`master-derived wallet differs for ${entry.wallet}`);
            verified++;
            if (amount === 0n) zero++;
            sum += amount;
        }
    }
    console.log(JSON.stringify({in_scope_wallets:walletCount,verified_wallets:verified,owner_wallet_matches:verified,
        zero_balances:zero,
        wallet_sum_raw:String(sum),master_supply_raw:supply?.toString() ?? null}));
}
main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
