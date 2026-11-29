/* Replay compared account prefixes from a single authenticated full shard BOC. */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {createHash} = require('node:crypto');
const {createRequire} = require('node:module');
const {blockId,checkBlockRoot,verifyShardPrestate,evidenceIO} = require('./verify_boundary_proofs.cjs');
const {verifyArchive} = require('./verify_boundary_finality.cjs');
const {verifyShardLink,shardPredecessor,shardAccounts,walletTransactions} = require('./verify_wallet_inclusion.cjs');
const {replay} = require('./replay_wallet_intermediate.cjs');
const localRequire = createRequire(path.join(__dirname,'../tools/ton-proof/package.json'));
const {Cell} = localRequire('@ton/core');
const {Executor} = localRequire('@ton/sandbox');

function prepare(full, context, catalog) {
    const shard = {...context.block,workchain:context.block.workchain_id};
    blockId(shard);
    assert.equal(createHash('sha256').update(full).digest('hex'),shard.file_hash,'shard BOC file hash differs');
    const roots = Cell.fromBoc(full);
    assert.equal(roots.length,1,'expected a single shard BOC root');
    checkBlockRoot(roots[0],shard);
    const accounts = shardAccounts(roots[0]);
    const wallets = [];
    const unresolved = [];
    let outsideBlock = 0;
    for (const wallet of Object.keys(catalog.wallets).sort()) {
        const rows = catalog.wallets[wallet];
        const saved = new Map(rows.map(row => [BigInt(row.lt),row]));
        assert(saved.size === rows.length && rows.every(row => row.mc_seqno === catalog.master_seqno),
            'invalid shard batch catalog interval');
        const cells = walletTransactions(accounts,wallet,shard.workchain);
        const lts = (cells?.keys() ?? []).sort((a,b) => a < b ? -1 : a > b ? 1 : 0);
        const targets = rows.filter(row => row.after === 'active' && row.code_after == null);
        const inBlock = targets.filter(row => cells?.has(BigInt(row.lt)));
        outsideBlock += targets.length-inBlock.length;
        if (!inBlock.length) continue;
        const targetLts = new Set(inBlock.map(row => BigInt(row.lt)));
        const last = lts.findLastIndex(lt => targetLts.has(lt));
        const prefix = lts.slice(0,last+1);
        const targetIds = prefix.filter(lt => targetLts.has(lt)).map(lt => saved.get(lt).tx);
        if (prefix.some(lt => !saved.has(lt))) {
            unresolved.push({wallet,targets:targetIds,reason:'incomplete_block_prefix'});
            continue;
        }
        const transactions = prefix.map(lt => {
            const row = saved.get(lt);
            const cell = cells.get(lt);
            assert.equal(cell.hash(0).toString('hex'),row.tx,'catalog transaction hash differs');
            return {row,boc:cell.toBoc().toString('base64'),
                shard_block:{workchain:shard.workchain,shard:shard.shard,seqno:shard.seqno}};
        });
        wallets.push({wallet,targets:targetIds,rows:prefix.map(lt => saved.get(lt)),transactions});
    }
    return {root:roots[0],shard,wallets,unresolved,outsideBlock};
}

function planBatch(full, context, catalog) {
    const {root,shard,wallets,unresolved,outsideBlock} = prepare(full,context,catalog);
    return {wallets:wallets.map(({wallet,rows,targets}) => ({wallet,rows,targets})),
        unresolved,outside_block:outsideBlock,predecessor:shardPredecessor(root,shard)};
}

async function replayBatch(full, context, catalog, prestates, master, proof, shardPrestates={}) {
    assert.equal(catalog.master_seqno,master.seqno,'shard batch master interval differs');
    const {root,shard,wallets,unresolved,outsideBlock} = prepare(full,context,catalog);
    verifyShardLink(shard,master,proof);
    const previous = Object.keys(shardPrestates).length ? shardPredecessor(root,shard) : null;
    const tvm = await Executor.create();
    const verified = [];
    const recovered = [];
    for (const group of wallets) {
        const {wallet,rows,transactions,targets} = group;
        const first = rows[0];
        const empty = first.before === 'nonexist' && first.previous_tx == null && BigInt(first.previous_lt) === 0n;
        let initial = empty ? null : prestates[wallet];
        if (Object.hasOwn(shardPrestates,wallet)) {
            assert(previous && !empty && !Object.hasOwn(prestates,wallet),'ambiguous saved shard prestate');
            initial = verifyShardPrestate(shardPrestates[wallet],previous,wallet,first,context.block.gen_utime);
        }
        if (initial === undefined) {
            unresolved.push({wallet,targets,reason:'missing_prestate'});
            continue;
        }
        const result = await replay({version:1,block:context.block,config:context.config,
            config_master_seqno:context.config_master_seqno,wallet,transactions,
            initial_account_boc:initial},tvm);
        verified.push(result);
        for (const state of result.states) {
            if (!targets.includes(state.tx)) continue;
            if (state.code_after && state.owner) recovered.push(state.tx);
            else unresolved.push({wallet,targets:[state.tx],reason:'unsupported_replayed_code'});
        }
    }
    return {version:1,master_seqno:master.seqno,shard_seqno:shard.seqno,block_file_hash:shard.file_hash,
        wallets:verified,recovered,unresolved,outside_block:outsideBlock};
}

async function main(args) {
    const {checked,read,digest} = await evidenceIO();
    if (args.length === 1 && args[0] === 'prestate') {
        const {response,predecessor,wallet,first,time} = read('/dev/stdin');
        console.log(JSON.stringify(verifyShardPrestate(response,predecessor,wallet,first,time)));
        return;
    }
    const [mode,blockFile,contextFile,catalogFile,...rest] = args;
    assert((mode === 'plan' && rest.length === 0 || mode === 'replay' && rest.length === 3) &&
        blockFile && contextFile && catalogFile,
        'usage: replay_shard_batch.cjs plan|replay BOC CONTEXT_JSON CATALOG_JSON [PRESTATES_JSON MASTER_ARCHIVE SHARD_PROOF_JSON]');
    const full = fs.readFileSync(blockFile);
    const context = checked(contextFile);
    const catalog = checked(catalogFile);
    assert(catalog.version === 1 && catalog.context_digest === context.digest,
        'shard batch catalog belongs to a different context');
    if (mode === 'plan') {
        console.log(JSON.stringify(planBatch(full,context,catalog),(_,v) => typeof v === 'bigint' ? v.toString() : v));
        return;
    }
    const [statesFile,masterArchive,proofFile] = rest;
    const prestates = checked(statesFile);
    assert(prestates.version === 1 && prestates.catalog_digest === catalog.digest,
        'shard batch prestates belong to a different catalog');
    const finality = await verifyArchive(masterArchive);
    const result = await replayBatch(full,context,catalog,prestates.wallets,finality.boundary,read(proofFile),
        prestates.shard_wallets);
    const report = {...result,catalog_digest:catalog.digest,context_digest:context.digest,
        prestates_digest:prestates.digest,finality_status_digest:finality.digest};
    console.log(JSON.stringify({...report,digest:digest(report)}));
}

if (require.main === module) {
    main(process.argv.slice(2)).catch(error => {console.error(error);process.exitCode = 1;});
}

module.exports = {planBatch,replayBatch};
