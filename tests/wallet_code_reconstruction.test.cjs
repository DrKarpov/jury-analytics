const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {test} = require('node:test');
const {gunzipSync} = require('node:zlib');
const {template,verifyPage} = require('../scripts/reconstruct_wallet_code.cjs');

const fixture = JSON.parse(gunzipSync(fs.readFileSync(path.join(__dirname,'fixtures/wallet-code-reconstruction.json.gz'))));
const {raw,boundary,wallet,tip,rows,page} = fixture;
const account = template(raw,boundary,wallet,tip);
const cursor = {tx:tip.tx,lt:tip.lt,state:tip.state_after};
const index = new Map(rows.map(row => [row.tx,row]));

test('reconstructs exact JURY post-states from an authenticated account page', () => {
    const result = verifyPage(account,index,page,cursor);
    assert.equal(result.exact,16);
    const expected = rows.filter(row => row.target).map(row => row.tx);
    assert.equal(expected.length,2);
    assert.deepEqual(result.recovered,expected);
    assert.deepEqual(result.unresolved,[]);
    const first = verifyPage(account,index,page.slice(0,8),cursor);
    const second = verifyPage(account,index,page.slice(8),first.next);
    assert.deepEqual(second.next,result.next);
    assert.deepEqual([...first.recovered,...second.recovered],expected);
    const targeted = verifyPage(account,index,page,cursor,true);
    assert.deepEqual(targeted,{...result,exact:expected.length});
});

test('keeps incorrect balance candidates unresolved and rejects a broken chain', () => {
    const indexOfTarget = rows.findIndex(row => row.target);
    const changed = structuredClone(page);
    changed[indexOfTarget].end_balance++;
    const result = verifyPage(account,index,changed,cursor);
    assert.equal(result.exact,15);
    assert.deepEqual(result.unresolved,[rows[indexOfTarget].tx]);
    assert.throws(() => verifyPage(account,index,page.slice(1),cursor),/breaks the authenticated account chain/);
    const first = verifyPage(account,index,page.slice(0,8),cursor);
    assert.throws(() => verifyPage(account,index,page.slice(9),first.next),/breaks the authenticated account chain/);
});

test('archival pages can reconstruct exact states using authenticated native coin flows', () => {
    const rawPage = page.map(({raw}) => ({raw}));
    const before = account.account.storage.balance.coins;
    const reconstructed = verifyPage(account,index,rawPage,cursor,true,before);
    const expected = rows.filter(row => row.target).map(row => row.tx);
    assert.deepEqual(reconstructed.recovered,expected);
    assert.equal(reconstructed.exact,expected.length);
    const first = verifyPage(account,index,rawPage.slice(0,8),cursor,true,before);
    const second = verifyPage(account,index,rawPage.slice(8),first.next,true,BigInt(first.previous_native_balance));
    assert.deepEqual([...first.recovered,...second.recovered],expected);
    assert.equal(second.previous_native_balance,reconstructed.previous_native_balance);
});
