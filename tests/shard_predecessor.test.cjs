const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {gunzipSync} = require('node:zlib');
const fixture = JSON.parse(gunzipSync(fs.readFileSync(path.join(__dirname,'fixtures/shard-predecessor.json.gz'))));

test('a real master descriptor authenticates an earlier shard block through its successor', () => {
    const {verifyShardLink} = require('../scripts/verify_wallet_inclusion.cjs');
    const {shard,proof} = fixture;
    const master = proof.masterchain_id;
    assert.doesNotThrow(() => verifyShardLink(shard,master,proof));
    assert.throws(() => verifyShardLink(shard,master,{...proof,links:proof.links.slice(0,1)}),/target shard block differs/);
    const forged = {...shard,file_hash:'00'.repeat(32)};
    assert.throws(() => verifyShardLink(forged,master,{...proof,links:[proof.links[0],{...proof.links[1],id:forged}]}),
        /predecessor identity differs/);
});

test('the account proof binds the original state and its last transaction to the previous shard block', () => {
    const {verifyShardPrestate} = require('../scripts/verify_boundary_proofs.cjs');
    const {account,wallet,shard,first,time} = fixture;
    const b64 = verifyShardPrestate(account,shard,wallet,first,time);
    assert.deepEqual(Buffer.from(b64,'base64'),Buffer.from(account.state,'hex'));
    assert.throws(() => verifyShardPrestate(account,shard,wallet,{...first,state_before:'00'.repeat(32)},time),
        /proved account state differs/);
    assert.throws(() => verifyShardPrestate(account,shard,wallet,{...first,previous_tx:'00'.repeat(32)},time),
        /proved last transaction differs/);
});
