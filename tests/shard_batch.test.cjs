const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {gunzipSync} = require('node:zlib');
const input = JSON.parse(gunzipSync(fs.readFileSync(path.join(__dirname,'fixtures/full-shard-batch.json.gz'))));
const full = Buffer.from(input.boc,'base64');

test('one authenticated shard block replays five states from two wallet prefixes', async () => {
    const {planBatch,replayBatch} = require('../scripts/replay_shard_batch.cjs');
    const plan = planBatch(full,input.context,input.catalog);
    assert.deepEqual(plan.wallets.map(({rows}) => rows.length),[2,3]);
    const result = await replayBatch(full,input.context,input.catalog,input.prestates,input.shardProof.masterchain_id,input.shardProof);
    assert.equal(result.recovered.length,5);
    assert.equal(result.wallets.length,2);
    assert.deepEqual(await replayBatch(full,input.context,{...input.catalog,wallets:Object.fromEntries(
        Object.entries(input.catalog.wallets).reverse())},input.prestates,input.shardProof.masterchain_id,input.shardProof),result);
});

test('a missing block prefix or prestate stays unresolved and a modified BOC fails verification', async () => {
    const {planBatch,replayBatch} = require('../scripts/replay_shard_batch.cjs');
    const changed = Buffer.from(full);
    changed[changed.length-1] ^= 1;
    assert.throws(() => planBatch(changed,input.context,input.catalog),/shard BOC file hash differs/);
    const wallet = Object.keys(input.catalog.wallets)[0];
    const incomplete = structuredClone(input.catalog);
    incomplete.wallets[wallet].shift();
    assert.equal(planBatch(full,input.context,incomplete).unresolved[0].reason,'incomplete_block_prefix');
    const result = await replayBatch(full,input.context,input.catalog,{},input.shardProof.masterchain_id,input.shardProof);
    assert.equal(result.recovered.length,2);
    assert.equal(result.unresolved[0].reason,'missing_prestate');
});
