// Optional historical getter cross-check. Install @ton/core and @ton/sandbox outside the repo.
const fs = require('node:fs');
const zlib = require('node:zlib');
const assert = require('node:assert/strict');
const { Cell, loadAccount } = require('@ton/core');
const { Blockchain } = require('@ton/sandbox');

async function main() {
    const fixture = JSON.parse(zlib.gunzipSync(fs.readFileSync(process.argv[2])));
    const cases = [
        { ...fixture.master, method:'get_jetton_data', expected:2000000000000000n },
        ...fixture.samples.map(entry => ({...entry, method:'get_wallet_data', expected:BigInt(entry.expected)}))
    ];
    for (const entry of cases) {
        const [state] = Cell.fromBoc(Buffer.from(entry.raw.state, 'hex'));
        const slice = state.beginParse();
        assert.equal(slice.loadBit(), true);
        const account = loadAccount(slice);
        slice.endParse();
        assert.equal(state.hash().toString('hex'), entry.row.state_after);
        assert.equal(account.storage.state.state.code.hash().toString('hex'), entry.row.code_after);
        const chain = await Blockchain.create();
        chain.now = fixture.block.gen_utime;
        await chain.setShardAccount(account.addr, {account, lastTransactionHash:0n, lastTransactionLt:0n});
        const data = await chain.runGetMethod(account.addr, entry.method);
        assert.equal(data.stackReader.readBigNumber(), entry.expected);
        if (entry.method === 'get_wallet_data') {
            assert(data.stackReader.readAddress());
            assert.equal(data.stackReader.readAddress().toRawString(),
                '-1:bf7e01ea11ccc2b302e99c112822f832aee254be7fd00ede5046379c63cc3796');
        }
        console.log(account.addr.toRawString(), entry.method, entry.expected.toString());
    }
}
main().catch(error => {
    console.error(error);
    process.exitCode = 1;
});
