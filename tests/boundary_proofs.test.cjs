const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const zlib = require('node:zlib');
const { test } = require('node:test');
const { verifyAccountProof, verifyDirectory, MASTER_ACCOUNT } = require('../scripts/verify_boundary_proofs.cjs');
const fixture = JSON.parse(zlib.gunzipSync(fs.readFileSync(path.join(__dirname,'fixtures/common-boundary-sample.json.gz'))));
const block = { ...fixture.block, workchain:-1, time:fixture.block.gen_utime };

test('real proofs bind the master and four wallets to the same master block', () => {
    for (const entry of [...fixture.samples, {...fixture.master,wallet:MASTER_ACCOUNT}]) {
        assert.equal(verifyAccountProof(entry.raw,block,entry.wallet,entry.row), entry.row.state_after);
    }
});

test('a valid proof for a different wallet cannot be replayed', () => {
    const [a,b] = fixture.samples;
    assert.throws(() => verifyAccountProof({ ...a.raw, proof:b.raw.proof }, block, a.wallet, a.row));
    assert.throws(() => verifyAccountProof(a.raw,{...block,root_hash:'00'.repeat(32)},a.wallet,a.row));
    assert.throws(() => verifyAccountProof(a.raw,block,a.wallet,{...a.row,lt:a.row.lt+1}));
});


test('archived block digests preserve integers wider than JavaScript Numbers', async () => {
    const { mkdtempSync, rmSync, writeFileSync } = fs;
    const { tmpdir } = require('node:os');
    const { createHash } = require('node:crypto');
    const { canonical } = await import('../docs/integrity.mjs');
    const folder = mkdtempSync(path.join(tmpdir(),'jury-proof-test-'));
    const hash = bytes => createHash('sha256').update(bytes).digest('hex');
    function save(name, unsigned) {
        const digest = hash(unsigned);
        writeFileSync(path.join(folder,name),unsigned.slice(0,-1)+',"digest":"'+digest+'"}');
        return digest;
    }
    try {
        const boundary = {workchain:-1,shard:block.shard,seqno:block.seqno,
            root_hash:block.root_hash,file_hash:block.file_hash,time:block.time};
        const blockDigest = save('block.json','{"boundary":'+canonical(boundary)+',"large_fee":12000000000000000001}');
        save('plan.json',canonical({boundary,wallet_tips:{},master_tip:{}}));
        const proof = await verifyDirectory(folder);
        assert.equal(proof.block_digest,blockDigest);
        assert.equal(proof.verified_wallets,0);
    } finally {
        rmSync(folder,{recursive:true,force:true});
    }
});
