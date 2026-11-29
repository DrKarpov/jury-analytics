const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const { gunzipSync } = require('node:zlib');
const { tmpdir } = require('node:os');
const { evidenceIO } = require('../scripts/verify_boundary_proofs.cjs');
const { verifyBlockProof, verifyArchive } = require('../scripts/verify_boundary_finality.cjs');
const fixture = JSON.parse(gunzipSync(fs.readFileSync(path.join(__dirname,
    'fixtures/masterchain-finality-sample.json.gz'))), (_,value,context) =>
    typeof value === 'number' && !Number.isSafeInteger(value) ? BigInt(context.source) : value);

test('a real signed forward link authenticates the historical boundary through a backward link', () => {
    const summary = verifyBlockProof(fixture.key,fixture.target,fixture.raw,fixture.forward_signatures);
    assert.equal(summary.forward_links,1);
    assert.equal(summary.backward_links,1);
    assert.equal(summary.quorums[0].signatures,66);
    assert.equal(summary.quorums[0].block_seqno,108250286);
    assert.equal(summary.quorums[0].signature_scheme,'simplex');
    assert(BigInt(summary.quorums[0].signed_weight)*3n > BigInt(summary.quorums[0].total_weight)*2n);
});

test('corrupted, repeated or insufficient signatures cannot authenticate a link', () => {
    const run = (mutate, expected) => {
        const proof = structuredClone(fixture.raw);
        mutate(proof.steps[0].lite_server_block_link_forward.signatures.signatures);
        assert.throws(() => verifyBlockProof(fixture.key,fixture.target,proof,fixture.forward_signatures), expected);
    };
    run(signatures => {
        const { signature } = signatures[0];
        signatures[0].signature = (signature[0] === 'a' ? 'b' : 'a') + signature.slice(1);
    }, /invalid Ed25519 signature/);
    run(signatures => signatures.push(signatures[0]), /duplicate validator signature/);
    run(signatures => signatures.splice(1), /insufficient signed validator weight/);
});

test('a chain must start at the configured checkpoint and reach the requested full block identity', () => {
    const verify = (proof, key=fixture.key, target=fixture.target) =>
        verifyBlockProof(key,target,proof,fixture.forward_signatures);
    assert.throws(() => verify(fixture.raw,{...fixture.key,root_hash:'00'.repeat(32)}), /checkpoint differs/);
    assert.throws(() => verify({...fixture.raw,complete:false}), /incomplete proof chain/);
    assert.throws(() => verify({...fixture.raw,steps:fixture.raw.steps.slice(0,1)}), /does not reach/);
    assert.throws(() => verify(fixture.raw,fixture.key,{...fixture.target,time:fixture.target.time+1}), /block time differs/);
    const forged = structuredClone(fixture.raw);
    const wrongTarget = {...fixture.target,file_hash:'00'.repeat(32)};
    forged.to.file_hash = wrongTarget.file_hash;
    forged.steps[1].lite_server_block_link_back.to.file_hash = wrongTarget.file_hash;
    assert.throws(() => verify(forged,fixture.key,wrongTarget), /previous block file hash differs/);
});

test('a backward link cannot substitute a proof of the wrong source state', () => {
    const proof = structuredClone(fixture.raw);
    const back = proof.steps[1].lite_server_block_link_back;
    back.state_proof = back.dest_proof;
    assert.throws(() => verifyBlockProof(fixture.key,fixture.target,proof,fixture.forward_signatures),
        /state proof does not match block update/);
});

test('Simplex metadata must name the correct candidate and carry the signed session and slot', () => {
    const verify = records => verifyBlockProof(fixture.key,fixture.target,fixture.raw,records);
    assert.throws(() => verify({}), /missing signature metadata/);
    const metadata = structuredClone(fixture.forward_signatures);
    const signed = metadata['108250286'];
    const candidate = Buffer.from(signed.candidate,'base64');
    candidate[20] ^= 1;
    signed.candidate = candidate.toString('base64');
    assert.throws(() => verify(metadata), /candidate block differs/);
    signed.candidate = fixture.forward_signatures['108250286'].candidate;
    signed.slot++;
    assert.throws(() => verify(metadata), /invalid Ed25519 signature/);
});

test('only verified raw evidence is archived and the report is reproducible offline', async () => {
    const { digest,write } = await evidenceIO();
    const directory = fs.mkdtempSync(path.join(tmpdir(),'jury-finality-test-'));
    function save(file, payload) {
        const checksum = digest(payload);
        write(file,{...payload,digest:checksum});
        return checksum;
    }
    try {
        const blockDigest = save(path.join(directory,'block.json'),{version:1,boundary:fixture.target,
            alternate:{prev_key_block_seqno:fixture.key.seqno}});
        const { target:boundary,...remainder } = fixture;
        const candidate = path.join(directory,'candidate.json');
        const payload = {version:1,block_digest:blockDigest,boundary,...remainder};
        save(candidate,{...payload,key_alternate:{...payload.key_alternate,key_block:false}});
        await assert.rejects(verifyArchive(directory,candidate),/checkpoint key block differs/);
        assert.equal(fs.existsSync(path.join(directory,'finality.json')),false);
        save(candidate,payload);
        const captured = await verifyArchive(directory,candidate);
        fs.unlinkSync(candidate);
        assert.deepEqual(await verifyArchive(directory),captured);
        assert.equal(captured.block_digest,blockDigest);
        assert.equal(captured.boundary.seqno,108169309);
    } finally {
        fs.rmSync(directory,{recursive:true,force:true});
    }
});
