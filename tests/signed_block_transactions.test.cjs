const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { gunzipSync } = require('node:zlib');
const { merkleRoot } = require('../scripts/verify_boundary_proofs.cjs');
const finality = require('../scripts/verify_boundary_finality.cjs');
const { verifyShard } = require('../scripts/verify_signed_block_transactions.cjs');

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
