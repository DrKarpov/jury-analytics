const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { gunzipSync } = require('node:zlib');
const { merkleRoot } = require('../scripts/verify_boundary_proofs.cjs');
const finality = require('../scripts/verify_boundary_finality.cjs');
const { verifyShard, verifyTransactionPage } = require('../scripts/verify_signed_block_transactions.cjs');
const { createRequire } = require('node:module');
const { Cell } = createRequire(path.join(__dirname,'../tools/ton-proof/package.json'))('@ton/core');
const { shardAccounts, walletTransactions } = require('../scripts/verify_wallet_inclusion.cjs');

function readFixture(name) {
    return JSON.parse(gunzipSync(fs.readFileSync(path.join(__dirname,'fixtures',name))), (_,value,context) =>
        typeof value === 'number' && !Number.isSafeInteger(value) ? BigInt(context.source) : value);
}

const known = readFixture('masterchain-finality-sample.json.gz');
const sample = readFixture('toncenter-signed-master-block.json.gz');
const link = known.raw.steps[0].lite_server_block_link_forward;

function verify(raw, signatures) {
    return finality.verifySignedMasterBoc(known.key,merkleRoot(link.config_proof),raw,signatures);
}

test('Toncenter archival BOC and Simplex signatures verify against the pinned key root', () => {
    const result = verify(sample.block,sample.signatures);
    assert.equal(result.block.seqno,108250286);
    assert.equal(result.quorum.signatures,66);
    assert.equal(result.quorum.signature_scheme,'simplex');
});

test('a changed block file or a changed validator signature is rejected', () => {
    const wrongBlock = structuredClone(sample.block);
    const bytes = Buffer.from(wrongBlock.data,'base64');
    bytes[bytes.length-1] ^= 1;
    wrongBlock.data = bytes.toString('base64');
    assert.throws(() => verify(wrongBlock,sample.signatures), /block file hash differs/);
    const wrongSignatures = structuredClone(sample.signatures);
    const signature = Buffer.from(wrongSignatures.signatures[0].signature,'base64');
    signature[0] ^= 1;
    wrongSignatures.signatures[0].signature = signature.toString('base64');
    assert.throws(() => verify(sample.block,wrongSignatures), /invalid Ed25519 signature/);
});

test('the shard proof binds the requested wallet, LT and transaction hash to the master block', () => {
    const input = readFixture('full-shard-batch.json.gz');
    const master = input.shardProof.masterchain_id;
    function tonlib(block) {
        return {'@type':'ton.blockIdExt',workchain:block.workchain ?? block.workchain_id,seqno:block.seqno,
            shard:String(BigInt.asIntN(64,BigInt('0x'+block.shard))),
            root_hash:Buffer.from(block.root_hash,'hex').toString('base64'),
            file_hash:Buffer.from(block.file_hash,'hex').toString('base64')};
    }
    const block = {'@type':'blocks.blockData',id:tonlib(input.context.block),data:input.boc};
    const proof = {'@type':'blocks.shardBlockProof',from:tonlib(master),mc_id:tonlib(master),mc_proof:[],
        links:input.shardProof.links.map(({id,proof}) => ({'@type':'blocks.shardBlockLink',id:tonlib(id),
            proof:Buffer.from(proof,'hex').toString('base64')}))};
    const [wallet, rows] = Object.entries(input.catalog.wallets)[0];
    const {lt,tx,previous_lt,previous_tx,state_before,state_after,time,before,after,aborted} = rows[0];
    const target = {wallet,lt:String(lt),tx};
    const [verified] = verifyShard(master,block,proof,[target]).transactions;
    assert.deepEqual(verified,{...target,previous_lt:String(previous_lt),previous_tx,state_before,state_after,
        time,before,after,aborted,in:rows[0].in,out:rows[0].out,alternate_success:rows[0].alternate_success});
    assert.throws(() => verifyShard(master,block,proof,[{...target,tx:'0'.repeat(64)}]), /transaction hash differs/);
    assert.throws(() => verifyShard({...master,seqno:master.seqno+1},block,proof,[target]), /proof start differs/);
});

test('a predecessor page must descend from the authenticated hash, LT and state', () => {
    const input = readFixture('full-shard-batch.json.gz');
    const [wallet, [first, second]] = Object.entries(input.catalog.wallets)[0];
    const account = walletTransactions(shardAccounts(Cell.fromBase64(input.boc)),wallet,0);
    const bocs = [second,first].map(row=>account.get(BigInt(row.lt)).toBoc().toString('base64'));
    const tip = {tx:second.tx,lt:String(second.lt),state_after:second.state_after};
    assert.equal(typeof verifyTransactionPage,'function','signed predecessor page verification is unavailable');
    const result = verifyTransactionPage(wallet,tip,bocs);
    assert.deepEqual(result.transactions.map(tx=>tx.tx),[second.tx,first.tx]);
    assert.equal(result.next.lt,'0');
    assert.throws(()=>verifyTransactionPage(wallet,tip,[...bocs].reverse()),/transaction hash differs/);
    assert.throws(()=>verifyTransactionPage(wallet,{...tip,state_after:'0'.repeat(64)},bocs),/state differs/);
});
