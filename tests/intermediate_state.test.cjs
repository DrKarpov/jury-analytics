const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {gunzipSync} = require('node:zlib');
const modulePath = '../scripts/replay_wallet_intermediate.cjs';
const fixture = JSON.parse(gunzipSync(fs.readFileSync(path.join(__dirname,
    'fixtures/historical-intermediate-sample.json.gz'))));
const walletCode = '4b8b6932a0f8207b9e6c63a23418141cdb08cd95caec88007b0559d57b168835';

test('replays both real transactions in one shard block and recovers missing historical code', async () => {
    assert.doesNotThrow(() => require.resolve(modulePath));
    const { replay } = require(modulePath);
    const result = await replay(fixture);
    assert.equal(result.shard_block.seqno,111604185);
    assert.equal(result.states.length,2);
    for (const [index,entry] of result.states.entries()) {
        assert.equal(fixture.transactions[index].row.code_after,null);
        assert.equal(entry.tx,fixture.transactions[index].row.tx);
        assert.equal(entry.state_after,fixture.transactions[index].row.state_after);
        assert.equal(entry.code_after,walletCode);
        assert(entry.owner);
    }
});

test('can resume from the exact intermediate account BOC and rejects a mismatched prestate', async () => {
    const { replay } = require(modulePath);
    const original = await replay(fixture);
    const suffix = {...fixture,transactions:fixture.transactions.slice(1),initial_account_boc:original.states[0].account_boc};
    assert.deepEqual((await replay(suffix)).states,original.states.slice(1));
    await assert.rejects(replay({...suffix,initial_account_boc:original.states[1].account_boc}),/prestate hash differs/);
});

test('the immutable TonAPI activation BOC reproduces the same first transaction state', async () => {
    const { replay } = require(modulePath);
    const expected = (await replay(fixture)).states[0];
    const boc = Buffer.from(fixture.activation.raw.alternate.raw,'hex').toString('base64');
    const single = {...fixture,transactions:[{...fixture.transactions[0],boc}]};
    assert.deepEqual((await replay(single)).states,[expected]);
});

test('rejects foreign blocks, changed state identities and reordered transactions', async () => {
    const { replay } = require(modulePath);
    const foreign = structuredClone(fixture);
    foreign.transactions[1].shard_block.seqno++;
    await assert.rejects(replay(foreign),/shard block differs/);
    const changed = structuredClone(fixture);
    changed.transactions[0].row.state_after = '00'.repeat(32);
    await assert.rejects(replay(changed),/saved state update differs/);
    await assert.rejects(replay({...fixture,transactions:[...fixture.transactions].reverse()}),/missing initial account BOC/);
});
