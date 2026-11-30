# Эксплуатация JURY Analytics

## Контуры и данные

| Контур | Файлы |
| --- | --- |
| Обнаружение переводов и чекпойнты | `indexer.py`, `provider.py`, `incremental.py`, `recovery.yml` |
| Независимое сравнение и исправления | `current_audit.py`, `recovery.py`, `history-audit.yml`, существующие repair-модули |
| Сборка Pages | `persistent_preview.py`, `public_beta.py`, `pages.yml` |
| Проверка в браузере | `integrity.mjs`, `app.mjs`, IndexedDB |

`main` содержит код, `data` содержит seed, append-only batches и исходные доказательства. Временный runner восстанавливает состояние из этих файлов. Ключи `TONCENTER_API_KEY` и `TONAPI_API_KEY` опциональны и поступают через Actions Secrets. UI работает со статическими файлами Pages.

Если обновление остановилось после сохранения промежуточных этапов, повторите итоговый этап на отдельной копии `data`. `--replay-only` проверяет контрольные точки аккаунтов, контрагентов, префиксов и мастер-кошелька, затем собирает итоговый журнал и экономическую проекцию без запросов и отправки изменений. Промежуточные файлы пересчитываются в указанной копии. В отчёте сохраняются digest входных этапов и итоговых проекций.

```sh
python3 scripts/live_pipeline.py --store /path/to/disposable-data \
  --report /path/to/live-replay.json --replay-only
```

`current-audit/v1/batch-*.json` — последовательные наблюдения, связанные предыдущим SHA-256. Fingerprint включает нормализованные переводы, последние доступные действия Toncenter из patch, классифицированные события после overlays и unresolved evidence. Старые наблюдения сохраняются. Для отчёта учитываются только наблюдения с fingerprint текущего состояния. Наблюдение `match` означает равенство двух мультимножеств по стороне, владельцу, количеству JURY, котируемому активу и его точной сумме. Отдельный `matched_with_swaps` исключает совпадения пустых наборов. Трассы с `unavailable` повторяются после часа; бюджет распределяется между новыми, историческими и повторными запросами. Согласие индексаторов не доказывает фактический settlement, полноту discovery или пригодность для PnL.

`holders/daily/YYYY-MM-DD.json` хранит первое успешное наблюдение UTC-дня. Последнее успешное чтение и статус попытки обновляются как прежде в `holders/latest.json` и `holders/status.json`. Новые наблюдения требуют согласия Toncenter и TonAPI по эмиссии, равенства сумме положительных балансов и проверки 9 десятичных знаков. Архивные форматы без поля `decimals` продолжают читаться. Дневные наблюдения привязаны к интервалу чтения, точность на конкретный блок не заявляется.

Манифест `release.json` связывает cutoff, SHA-256 снимка и SHA-256 evidence. Браузер сверяет оба digest, валидирует данные и lineage до замены кеша. Тот же манифест допускает обновление страницы без повторной загрузки снимка. При HTML/JS из более нового релиза и отсутствующем манифесте предусмотрен переход через старый `snapshot.json`. Старые или повреждённые данные и несовпадение манифеста со снимком оставляют ранее проверенную версию.

## Проверка и восстановление

1. По [Actions](https://github.com/DrKarpov/jury-analytics/actions) сверить `event=schedule`, branch и вывод этапов с содержимым `data` и текущим `snapshot.json`. Использовать фактическое время cutoff. `workflow_dispatch` подходит для восстановления, но учитывается отдельно от cron. GitHub может задержать расписание и заменить ожидающий job общей concurrency-группы.
2. При сетевой ошибке проверить класс HTTP/transport и квоты. При несовпадении исторической строки остановить публикацию и сохранить доказательства для ревью. Для повреждённого batch проверить SHA, имя, предыдущий digest и последний валидный head. Восстановление ведётся из сохранённого Git ref в отдельный checkout. Обычный fast-forward push блокирует запись поверх конкурирующего коммита.
3. Pages собирает артефакт из pinned checkout двух веток. Проверки Python, JS и реального browser smoke обязательны. Перед deploy job повторно проверяет source/data SHA, чтобы ручной повтор старого job не опубликовал устаревший артефакт. При superseded build запускать новую сборку из актуальных refs. При невалидном build/deploy остаётся прошлый успешный релиз.
4. Для проверки восстановления из истории воспроизвести бета-артефакт из зафиксированных коммитов. Рабочая база, логи и raw repair evidence остаются в checkout данных. Git backup следует делать отдельным `git bundle` или mirror обеих веток в независимое хранилище. Политика retention и тест из внешнего backup остаются открыты.

Recovery обрабатывает до двенадцати одночасовых окон за запуск в пределах сетевого бюджета. Полностью проверенные окна сохраняются последовательно. Если бюджет окон исчерпан, `stop_reason=window_limit` и `remaining_seconds` показывают причину и остаток. После успешных Genesis, аудита, DeDust liquidity и arbitrage в `main` recovery дополнительно проверяет возраст последнего сохранённого журнала. При возрасте больше 45 минут он входит в общую очередь записи `data` и повторно измеряет возраст перед работой. События `workflow_run` учитываются отдельно от cron.

```sh
git worktree add --detach ../jury-data-check bde145dae1afc55a2275c46adf553806f0ac792c
JURY_HISTORY_FIXTURES=../jury-data-check python3 -m unittest discover -s tests -v
node --test tests/*.test.mjs
out=$(mktemp -d)
python3 scripts/public_beta.py --store ../jury-data-check --out "$out" \
  --source-sha "$(git rev-parse HEAD)" --data-sha "$(git -C ../jury-data-check rev-parse HEAD)"
node tests/check_public_beta.mjs "$out"
python3 tests/persistent_browser_test.py "$out"
```

Последняя проверка требует Playwright Chromium. Payout regression с отдельными raw fixtures запускается в соответствующем Actions workflow.

## Генезис и полная история JURY

Контрольная точка `416731d` имеет cutoff 27 ноября 2026, 16:24:09 UTC. Toncenter и TonAPI подтвердили развёртывание мастера JURY 18 ноября 2026 в 09:15:28 UTC, LT `117446032000001`, tx `b6d564b65ad5b8aeb80821f30752da3d03393e2991a5c9ae269419a04a728481`. Самая ранняя запись текущего индекса переводов датируется 19 ноября, 10:59:24 UTC. История мастера включает пять исходящих сообщений JURY раньше этого перевода.

Сверка связала 809 транзакций мастера от развёртывания до его последней транзакции на cutoff по `prev_trans_lt` и `prev_trans_hash`. Оба провайдера согласились по 623 исходящим `jetton_internal_transfer`: 1 млн JURY из одного сообщения после opcode `0x642b7d07` и ещё 1 млн JURY из 622 сообщений после opcode `0x0bf470f5`. Старый отчёт lifecycle включал первую группу. Суммы подсчитаны по исходящим сообщениям. Для доказанного зачисления проверяется отдельная успешная транзакция получателя с тем же message hash и суммой.

```sh
python3 scripts/master_history.py --store /path/to/pinned-data --out /path/to/master-history.json \
  --receipts-dir /path/to/receipts --receipt-limit 20
```

Проверенные зачисления сохраняются отдельными файлами с digest и переиспользуются при следующем запуске. Перед подтверждением полной истории требуется пройти транзакционные цепочки jetton-кошельков со старейших известных зачислений, замыкать множество кошельков по фактическим доставкам, учитывать контракты с нулевым остатком и сравнивать конечные балансы и эмиссию на общей границе. Сопоставление истории мастера само по себе не подтверждает охват последующих переводов и сделок.

[Транзакция развёртывания в Tonviewer](https://tonviewer.com/transaction/b6d564b65ad5b8aeb80821f30752da3d03393e2991a5c9ae269419a04a728481)

### Persistent genesis recovery

The separate `genesis.yml` workflow reconstructs the master at the fixed historical cutoff 1795796649, independently of the changing beta cutoff. `genesis/v1/master.json` is immutable. Each successful receipt stores both provider responses and is revalidated by replay; failures remain pending and are revisited after unattempted messages. The first run reconstructs evidence not previously committed by Codex. No seed or trade metrics are changed. The next stage is account-chain traversal starting from these verified receipts. Schedule execution remains unproven.

`wallet_history.py` pins each account tip at the same genesis cutoff and persists ascending predecessor-linked pages under `genesis/v1/wallet-history/accounts`. It compares transaction identity, message hash/endpoints, state hashes and decoded relevant token amounts from both providers; root accounts come from independently replayed master receipts. Outgoing internal-transfer messages from linked accounts create candidates; a matching non-aborted recipient transaction is required before expanding the graph. Unmatched edges and provider disagreements remain explicit. This is not yet a token balance ledger, verified wallet code/owner binding, burn reconciliation or global completeness proof. Both workflows share a writer lock; scheduled execution still needs evidence.

`wallet_reconcile.py` checks master receipts against scanned account chains and compares matched internal message deliveries with the original transfer index by both endpoint transaction hashes and exact amounts. It records unmatched messages and possible missing or conflicting index records, without treating hash/amount agreement as owner identity or changing public trade metrics. Wallet traversal now alternates recipient frontier and root discovery, to avoid starving the former as new master receipts arrive.

The genesis workflow runs one bounded backfill round on schedule and up to two on push/manual execution when the prior receipt checkpoint has zero pending receipts. A newly pinned account with exactly one predecessor-linked transaction can reuse the independently compared tip row; multi-transaction or resumed accounts continue normal two-provider page fetching. Each round commits completed receipts, wallet pages and reconciliation separately; interrupted later stages do not erase prior commits. Primary discovery is attempted before and after backfill; current trace audit is attempted afterwards. These independent optional stages can fail without invalidating historical checkpoints; inspect each step, not only the overall workflow conclusion. Recipient targets with the most unresolved inbound edges take priority within their traversal slot. Pages rebuilds after successful genesis execution, retaining the superseded-artifact guard. This does not certify the historical timestamp as a common masterchain block or replace the final ledger acceptance gate.


`genesis/v1/wallet-history/reconciliation-status.json` is the signed compact summary of the full reconciliation file (linked by its digest). It partitions primary rows at the anchor into hash/amount matched endpoints, other observed hashes and hashes not yet observed on linked chains; these are discovery diagnostics, not transfer classification. Gap reasons examine all scanned accounts, including unlinked and failed transactions, without extending the verified graph. Mint receipt census separates observed rows from unscanned and conflicting rows. A test-only source change also triggers Pages validation; freshness guard remains in force.


StateInit diagnostics: `wallet_stateinit.py` distinguishes the full Toncenter StateInit root hash (including explicit fixed_prefix_length=8) from the unprefixed code/data comparison hash used by TonAPI. It checks the full declared hash, the remaining 248 address bits and observed owner shard prefix, as well as historical code and JURY master data prefix; unknown encodings remain unresolved. `wallet-stateinit.yml` and `wallet-identity.yml` produce read-only diagnostic artifacts; their workflow success alone does not imply successful matches. Refer to logs and pinned refs in PROGRESS.md. No historic owner binding is automatically installed.

The StateInit workflow also runs `wallet_deployment.py` on linked non-mint accounts. It re-fetches a bounded sample of activation transactions by inbound message hash, replays normalized historical rows exactly, applies StateInit checks, and reports code observation gaps across saved chain rows. The diagnostic artifact contains raw successful observations and unresolved reasons; it is not yet a persistent incremental proof store. No data-branch write occurs. To continue, use the latest actual run and pinned refs, then add append-only replayable capture rather than rerun the same sample indefinitely.

Linked activation diagnostics retain raw failed and successful captures in the report and may retry the same historical LT through the account endpoints if message endpoint replay fails. Each attempt independently must replay the saved normalized row and pass StateInit checks, and missing historical code remains unresolved. The report is a bounded diagnostic, not a permanent evidence database.

Persistent linked deployment evidence is now written by the genesis workflow after historical traversal, under its existing writer lock. `genesis/v1/wallet-deployment/observations/*.json` are immutable signed records, tied to the original activation row and tip digest. Successful records replay exact raw proof; missing-code blockers replay rejection and are not verified identities. Other failures remain retryable. `status.json` distinguishes cumulative saved matches, blockers, and remaining activation candidates. Old read-only diagnostic artifacts are not automatically imported; first persistent pass recaptures evidence. The optional stage is bounded to 80 seconds of network budget and does not prevent subsequent primary discovery; check actual step conclusion and checkpoint, not only overall workflow status.

## Обязательный контроль эксплуатации

См. [ARCHITECTURE.md](ARCHITECTURE.md). До финальной приёмки требуется единый исторический/live pipeline, независимый discovery, отдельные watermarks для discovery/verification/publication, измерение реальных cron запусков и backlog age, тесты отказов/late arrivals/replay/restore, минимум 72 часа автономного наблюдения и проверка фактической пропускной способности и стоимости инфраструктуры. Не считать workflow success подтверждением покрытия. Текущие процедуры выше описывают бету, а не завершённую архитектуру.

`canonical_movements.py` and `continuation_shadow.py` are read-only shadow checks. The latter captures raw two-provider account tips/pages at a timestamp cap after the historical anchor, verifies the prior chain and replays them through the same normalized graph projection. It samples complete existing linked accounts, does not yet advance the production cursor, discover all new accounts, or certify a common finalized block boundary. Inspect actual report counts and failure reasons rather than workflow success alone.

`continuation/v1/accounts/<wallet>/page-*.json` holds immutable signed raw continuation envelopes. The `continuation_store.py` optional recovery step replays them against the completed historical prefix and previous record digest, prioritizes unfinished target and least recently checked accounts, retries recorded failures after 600 seconds, and writes a compact `continuation/v1/status.json`. It does not update public metrics. Inspect `accounts_reached_current_target` separately from cumulative accounts/rows; target is a primary timestamp, not common finalized block. A first successful pass does not demonstrate actual scheduled cadence, repeat catch-up or new-wallet discovery.

Continuation scheduling now interleaves refresh and first-time capture rather than starving previously saved accounts; unfinished pages first in the refresh lane. `continuation/v1/frontier.json` lists unmatched successful post-anchor internal messages observed in the sampled linked graph with peer discovery state, and its digest is included in status. Peers absent from historical graph are candidates only, not proven newly deployed wallets. Inspect `replayed_previous_envelopes`, `resumed_accounts_this_run`, `resumed_rows_this_run` and target coverage separately; a resumed unchanged tip is not a new transaction. This remains shadow, with independent block/master/new-account discovery still required.

`continuation/v1/counterparts/<side>-<message>.json` stores raw two-provider opposite endpoint observations, validated against the original saved normalized endpoint. `counterpart-status.json` measures current frontier coverage separately from cumulative evidence and `counterpart-pending.json` records retryable failures. The unified replay can extend a previously verified prefix when the transaction predecessor hash, LT and state hash match its exact tip. `counterpart_prefix_extensions` records accepted rows, paired deliveries and conflicts. If the prefix has a gap, the saved record remains available for discovery. The recovery job uses a bounded provider stage and the shared writer lock.

`continuation/v1/peer-prefixes/<wallet>/page-*.json` is immutable raw predecessor evidence pinned to a previously validated counterpart transaction. `peer-status.json` reports complete prefixes, initial StateInit matches, explicit blockers and isolated projection results; `peer-pending.json` stores retryable capture failures. The stage does not install new production owner bindings or balances. A complete prefix ends at the evidence transaction, not necessarily current account tip. Future continuation and global discovery remain required.

`continuation/v1/master/base.json`, `pages/page-*.json`, and `receipts/*.json` are immutable raw evidence for master continuation. The legacy anchor row must match both raw providers before accepting subsequent shared-cursor pages. `status.json` records target reached, new rows, token opcode observations, confirmed recipient deliveries and unresolved cases; `pending.json` records retryable receipt failures. These are observations, not mint/burn/supply conclusions or public graph roots. The optional recovery stage is bounded to 55 seconds of network budget; overall timeout now 22 min, not a measured run duration. Verify schedule history and actual stage results separately.

`continuation/v1/peer-accounts/<wallet>/page-*.json` contains immutable raw shared-cursor extensions of identity-supported counterpart prefixes that end after anchor. `unified-status.json` binds the combined replay counts/digest, master root candidates, peer cursor coverage and conflicts; `unified-frontier.json` contains unmatched messages in that combined graph. The counterpart stage consumes both the current regular frontier and the previous verified unified checkpoint. A unified-only edge with no regular source row is captured with exact raw origin and counterpart responses. Replaying the counterpart does not depend on the current frontier or on a new peer prefix that might have been discovered from that same evidence. Master receipt roots without rows enter a bounded predecessor-prefix pass. Verify real stage, not just green workflow; total recovery timeout is 24 minutes, not observed runtime.

`live_pipeline.py` runs the existing five shadow stages in dependency order, validates current target/master and cross-stage evidence counts/digests, then checkpoints each stage separately. Fatal process or integrity failure stops dependent stages, retains already committed evidence and writes `live-pipeline-stage-report` artifact. Bounded pending failures/stop reasons are reported as degraded, not silently certified. On full execution `continuation/v1/pipeline-status.json` records operational outcomes, source/data refs and timing. Failed run artifacts supersede older successful operational status for monitoring. This is not completeness, balance or schedule acceptance. Recovery job timeout 18 minutes; actual run time must be measured independently.

`block_pilot.py` is a read-only, bounded feasibility workflow. It selects two adjacent masterchain intervals around saved post-anchor observations and independently enumerates provider pages, checks duplicate IDs, primary mc sequence, common transaction identity, terminal pages and saved-row overlap. `independent-block-pilot` artifact contains compressed raw responses and signed report; no data-branch cursor or publication is changed. Generic Jetton opcodes and wallet code are discovery hints, not JURY identity. Incomplete/mismatched enumeration is a measured result, not successful global coverage; inspect the report rather than workflow conclusion.

`continuation/v1/ledger-status.json` is a compact derived shadow journal report produced within unified replay and checked by live_pipeline. Its historical and combined summaries include journal/exception/wallet-net digests; full deterministic postings can be regenerated using delivery_journal.build on the same pinned compared inputs. Master distributions are observed source postings, not asserted issuance; unmatched deliveries, burns, failures and negative partial nets are not verified balances. No PnL or public metrics consume this report. Inspect actual DELIVERY JOURNAL log and digest binding after each run.

`continuation/v1/ledger-repair.json` contains diagnostic unresolved message routes and partial-negative-net accounts, bound by digest to ledger and unified status. No inferred balance repair. Regular continuation prioritizes eligible missing peers from freshly replayed legacy post-anchor frontier for at most half the slots, honoring backoff and ordinary refresh/discovery. Inspect `prior_frontier_edges_closed`, `new_frontier_edges`, and `selected_accounts_with_frontier_messages` separately (last includes ordinary slots too). Historical and unified-only unresolved routes remain diagnostic until acquisition integration is verified.

Historical traversal reads the last coherent signed ledger repair/ledger/unified report when present. Exact current unresolved inbound identity and incomplete peer eligibility gate its focus lane (one in three successful-page slots). Regular continuation prioritizes eligible negative-net missing senders not yet covered through receipt time within its existing half-budget focus lane. Inspect historical matched hints and live selected accounts. No public metric changes.

`continuation/v1/execution-observations/<tx>.json` is immutable raw two-provider execution evidence tied to the original saved chain row. `execution-status.json` binds current candidate counts, replayed observations and explicit execution statuses to ledger/repair digests; `execution-pending.json` holds retryable failures. Aborted request with no observed token settlement is not proof of zero jetton balance delta or refund. Unified stage adds bounded 8 tx/24s capture; no public posting changes. Recovery replays latest available historic checkpoint; distinguish newer genesis data from older ledger cutoff.

`holders/latest.json` new observations retain `wallets` alongside owners; validate exact wallet census and owner aggregation, read legacy snapshots without wallets. Public holder evidence remains owner-only. `continuation/v1/balance-diagnostic.json` compares journal observed nets to current positive holder wallets and records time scopes, cursor coverage and discrepancy rows. This is not a block-pinned balance proof. Check holder refresh status and observation age before interpreting results.

Regular continuation reads the coherent previous balance diagnostic only as acquisition hints. Eligible discrepancies not already covered through the earlier of observation time and new journal target are ranked by exact absolute difference. At most one-third of original slots, with at least one-third reserved for ordinary refresh/discovery after message closure. Reports measure eligible, selected, covered-through-observation and outside-eligible counts; not a balance correction. Previous holder snapshot can be later than new journal cutoff; do not mark coverage of that snapshot until the cursor actually reaches it.

`continuation/v1/holder-candidates`, `holder-prefixes`, `holder-accounts` hold immutable census-nominated raw tips, predecessor pages and cursor extensions. `holder-discovery-status.json` reports candidates, identity-supported and graph-linked prefixes separately; pending files track retries. Holder census is not a root or an accounting adjustment. Initial owner comparison is not owner continuity. Only exact graph-linked deliveries enter the journal. Inspect new status and projection digest.

Regular continuation replays holder-discovery evidence and prioritizes eligible senders of exact successful inbound holder receipts in its existing closure lane. `holder_sender_hint_counts_before/after` distinguish observed matching send, sender requiring catch-up, covered without matching message and outside eligibility. A covered missing message is not blindly retried on stale evidence. No new root/posting is inferred; inspect actual graph linkage in holder-discovery-status.json.

`continuation/v1/economic-status.json` is a compact deterministic diagnostic mapping of legacy economic claims to exact paired deliveries; digest-bound to ledger, projection, history head and current audit revisions. Full mapping regenerated with economic_bridge.bind/run on pinned inputs. Counts are movement/claim counts, not verified trades. Bound swap claim with matching endpoint audit still lacks raw protocol settlement, fee and historical owner proof. No quote/volume/PnL promotion. Inspect unbound/mismatch categories and actual tests before adding protocol adapters.

`continuation/v1/economic-raw/v2/observations/<trace>/capture-*.json` хранит ответы TonAPI, включая неполные и несовместимые. Последовательные записи каждой трассы связаны через SHA-256, одинаковый последний ответ при повторе не дублируется. Вывод адаптера каждый раз вычисляется из последнего capture и текущих независимо сверенных строк. Исходный архив и очередь v1 остаются в прежнем формате. `economic-status.json.raw_direct_transfer` показывает проверенные формы прямого перевода и число ответов, требующих разбора. `raw_route_inputs` — отдельная статистика графов, кандидатов STON.fi v2 / DeDust v2 и связанных плеч JURY. Историческая идентичность, правила протоколов и quote settlement требуют отдельных доказательств.

Текущий лимит восстановления — шесть запросов в пределах 22 секунд. Очередь распределяет первые пять доступных слотов между legacy transfer, историческими и новыми неклассифицированными трассами, STON.fi v2 и DeDust v2. Шестой слот отдаётся самому старому доступному повтору. Для экономического этапа `unified_shadow.py --raw-limit 0` воспроизводит сохранённые трассы без новых экономических запросов. Остальные части команды входят в обычный shadow и могут обращаться к провайдерам. Для диагностики используйте отдельную рабочую копию `data`, где cutoff `update-status.json` совпадает с `continuation/v1/status.json` и сохранены зависимые этапы. Для среза из PROGRESS подходит `dee6bc1bd4078517f35574d2e4b6fe90ed5e5bea`.

Офлайн-регрессия запускается командой `python3 -m unittest discover -s tests -p test_direct_transfer_adapter.py -v`. Файл `tests/fixtures/tonapi-economic-traces.json.gz` содержит снимки публичного `TonAPI /v2/traces/<trace>` от 28.11.2026, строки из проверенных исторических и пост-исторических цепочек и привязку к движению. Значения взяты из `data` 5572607 и проверены на срезе dee6bc1. Для отдельного прогрева архива используйте `economic_raw.archive_capture` с trace ID, исходным JSON и временем получения. `economic_raw.replay` восстанавливает последний digest перед дозаписью. Счётчики запросов, времени и записанных байтов в `raw_direct_transfer.acquisition` описывают общий этап получения трасс. Сверяйте их с количеством подтверждённых форм и графов, у которых есть все внутренние сообщения.

При переходе в новую сессию использовать HANDOFF.md, затем AGENTS/ROADMAP/ARCHITECTURE и последние записи PROGRESS. Обновить actual refs и статусы до действий. Передача не требует сброса evidence, изменения ветки data или запуска нового проекта.

### Доказательства расчёта и пакетный сбор

`economic-status.json.raw_route_inputs` отдельно считает причинные графы, плечи с точными суммами и плечи с совпавшей исторической версией контрактов. Правило `native_dex_settlement_v1` сверяет тела и суммы сообщений с BOC транзакций. STON.fi v2 использует сумму pTON и успешный `pay_to`. DeDust CPMM v2 сопоставляет вход, выход, адреса и комиссии события пула с причинной доставкой JURY и нативным расчётом. Неподдержанные маршруты, неуспешные callbacks и неоднозначные привязки остаются в диагностике. Для STON.fi комиссии пока неизвестны. Сумма прикреплённого TON хранится отдельно от суммы обмена.

Исторический код должен совпасть до и после исполнения. Состояние до транзакции можно получить из её действительного предшественника, если совпали account, LT, hash и state hash. Пустые поля Toncenter остаются явным ограничением даже при подтверждённом payload. В регрессии `tests/fixtures/toncenter-dex-transactions.json.gz` сохранены 22 строки Toncenter, снятые 28.11.2026; они сверяются с BOC примеров из основного архива трасс. [STON.fi v2 ABI](https://github.com/ston-fi/dex-core-v2/blob/af0a955cc835af9697cd383e201fefcbe1a6a87e/contracts/common/op.fc) · [DeDust CPMM v2 ABI](https://hub-beta.dedust.io/docs/cpmm-v2/reference/pool)

Shadow формирует `continuation/v1/economic-raw/v2/backfill-plan.json`: до 400 трасс с исходными digest и до 64 хешей транзакций, которых не хватает для проверки кода. После появления плана на `data` workflow `economic-backfill.yml` можно запустить вручную с `main`. Он использует общий writer lock, делает до трёх частей по 30 запросов и сохраняет каждый завершённый отрезок. `backfill-progress.json` привязан к digest плана. Повторный запуск пропускает записанные наблюдения, а HTTP 404 откладывает только соответствующую трассу. Ответы Toncenter сохраняются под `contract-observations/`, а сырые ответы TonAPI под `observations/`. Оба пути защищены от изменения в `checkpoint.sh`.

Для локального повтора используйте копию `data` с планом и команду `python3 scripts/economic_backfill.py --store /path/to/data-copy --limit 15 --seconds 30`. Этот прогон собирает доказательства и сохраняет `backfill-status.json`. Интерпретация выполняется следующей проверкой shadow на закреплённом срезе.

Genesis получает до 60 активаций одним запросом Toncenter по хешам, независимо сверяет каждую транзакцию в TonAPI и сохраняет принятые ответы в прежнем формате. При расхождении остаётся прежний поиск по сообщению и точному LT. Несовпавшие и временно недоступные строки заносятся в `genesis/v1/wallet-deployment/pending.json` и возвращаются в очередь после 600 секунд. Смотрите `batch_returned`, `capture_methods` и `pending_activation_failures` вместе с общими `persisted_matches` и `persistent_unresolved_candidates`.


### Продолжение объединённого графа

`counterpart-status.json` отдельно считает текущие регулярные и новые unified-only задачи, повторно сверяет старый checkpoint по cutoff, проекции и digest. Уже закрытые регулярными строками пары пропускаются. Записи формата v2 несут сырые ответы исходной транзакции, когда её нет в регулярной цепочке; v1 по-прежнему проверяется против сохранённых регулярных строк.

`master-wallet-prefixes` хранит страницы полной цепочки, закреплённой квитанцией мастер-контракта. До завершения prefix и подтверждения первоначального StateInit изолированная квитанция не добавляет строки кошелька в проекцию. Готовые префиксы продолжаются через `master-wallet-accounts`. Источники peer, holder и master чередуются в пределах общего бюджета, первый выбирается по готовности и давности курсора. Сравнение остатков учитывает курсоры принятых префиксов с достигнутой целью. Проверяйте `cursor_attempts_by_source`, `master_wallet_prefixes` и количество неподтверждённых сообщений в журнале.

### Сверка состояний на одном мастер-блоке

`balance_boundary.py` восстанавливает полный исторический журнал, закрепляет последний наблюдённый мастер-блок и сверяет хеши блока с Toncenter и TonAPI. Проводки отправки и получения срезаются независимо по номеру мастер-блока. Применённые отправки с более поздней квитанцией остаются в транзите. Отдельно показываются сумма известных кошельков, остаток в транзите, наблюдённая эмиссия и фактический охват, включая нулевые остатки.

Сырые ответы liteserver с BOC и proof записываются по адресу в `genesis/v1/balance-boundary/<seqno>/observations/`. Повтор проверяет версии по SHA-256, сопоставляет хеш состояния и код с исторической транзакцией, проверенной двумя провайдерами, затем декодирует ожидаемую версию кода. Временные ошибки остаются в очереди. Изменение плана на уже закреплённом блоке останавливает запись в прежнюю линию доказательств.

`verify_boundary_proofs.cjs` независимо проверяет Merkle-пути от закреплённого master root до shard descriptor, shard state и точного листа аккаунта. Сверяются хеш BOC, последняя транзакция и LT. `status.json` содержит сравнение сумм, `merkle-status.json` — проверку включения. [Официальный TON TL-B](https://github.com/ton-blockchain/ton/blob/master/crypto/block/block.tlb)

`capture_boundary_finality.py` сохраняет ответы для более раннего ключевого блока и цепочки доказательств. `verify_boundary_finality.cjs` проверяет набор и вес валидаторов, обычные подписи или финальные голоса Simplex и Merkle-путь предыдущего блока, если цепочка содержит обратную связь. Он публикует `finality.json` только после успешной проверки, а `finality-status.json` пересчитывает без сети. Начальный ключевой блок согласован между Toncenter и TonAPI. [Правила проверки TON](https://github.com/ton-blockchain/ton/blob/master/crypto/block/check-proof.cpp) · [Форматы подписей TON](https://github.com/ton-blockchain/ton/blob/master/crypto/block/signature-set.cpp)

`reconcile_boundary.py` связывает отчёты по границе, плану и архиву наблюдений. `reconciliation-status.json` отмечает `reconciled`, когда все известные исторические кошельки прошли сравнение и Merkle-проверку, а их сумма с доставками в пути совпала с доказанным supply. При частичном охвате виден `pending`, при расхождениях — `discrepancy`. Область отчёта ограничена исторической когортой и закреплённой границей.

Локально для отдельной копии `data`:

```sh
npm ci --prefix tools/ton-proof --ignore-scripts
python3 scripts/balance_boundary.py --store /path/to/data --evidence /path/to/output --limit 30
node scripts/verify_boundary_proofs.cjs /path/to/output
folder=/path/to/output/108169309
candidate=$(mktemp)
python3 scripts/capture_boundary_finality.py "$folder" > "$candidate"
node scripts/verify_boundary_finality.cjs "$folder" "$candidate"
python3 scripts/reconcile_boundary.py "$folder"
rm -f "$candidate"
```

Для холодного повтора используйте тот же источник, архив и `--limit 0`. Запустите проверку финальности без аргумента `candidate`, затем пересчитайте сводку. Ручной workflow `balance-boundary.yml` на `main` сохраняет до двух порций, проверяя целостность между ними и используя общий writer lock. Он записывает доказательство финальности и сводку после чекпойнтов состояний.

Независимая проверка TVM на сохранённых BOC выполняется командой `node tests/check_boundary_getter.cjs "$folder"`. Она запускает `get_wallet_data`, `get_jetton_data` и `get_wallet_address`, чтобы проверить остатки, supply и точное соответствие адреса каждому владельцу на этой границе. Тот же скрипт принимает `tests/fixtures/common-boundary-sample.json.gz`. Версии `@ton/core` и `@ton/sandbox` закреплены в `tools/ton-proof/package-lock.json`.

### Промежуточное состояние кошелька внутри shard-блока

Для конкретной сохранённой транзакции `capture_wallet_intermediate.py` находит начало цепочки кошелька в её shard-блоке. Скрипт получает исходные BOC и конфигурацию TON. Для активного кошелька он принимает состояние предыдущего мастер-блока только при совпадении с хешем до первой транзакции. Для первой активации с сохранённым доказательством он повторно проверяет этот BOC и запрашивает только заголовок блока и конфигурацию.

```sh
npm ci --prefix tools/ton-proof --ignore-scripts
python3 scripts/capture_wallet_intermediate.py --store /path/to/data --wallet "$wallet" --tx "$tx" > candidate.json
node scripts/replay_wallet_intermediate.cjs candidate.json > replay.json
```

Replay проверяет digest входа, хеш каждой исходной и восстановленной транзакции, связь предшественников и точные хеши состояний до и после. Для известного кода JURY он извлекает владельца из восстановленных данных. Подход подтверждает промежуточные состояния относительно сохранённых строк сравнения двух провайдеров. [Эмулятор транзакций TON](https://github.com/ton-blockchain/ton/blob/master/emulator/transaction-emulator.cpp)

Сохраните ответы TonAPI `get_shard_block_proof` и `list_block_transactions` для полного идентификатора shard-блока. Для списка используйте `mode=167`, адрес кошелька, LT перед первой нужной транзакцией и число транзакций в префиксе. Подготовьте архив финальности для `masterchain_id` из первого ответа. Команда проверит подписи, Merkle-пути и TVM replay. Она принимает прямую ссылку из мастер-блока и цепочку последовательных ссылок `prev_ref` внутри того же шарда. Для ссылок через разделение или слияние шардов нужна отдельная проверка. [Официальная схема liteserver](https://github.com/ton-blockchain/ton/blob/master/tl/generate/scheme/lite_api.tl)

```sh
node scripts/verify_wallet_inclusion.cjs "$master_archive" candidate.json shard-proof.json transaction-proof.json
```

Если доступен полный BOC shard-блока, один проход проверяет все известные префиксы кошельков в этом блоке с отсутствующими хешами кода. Подайте полный BOC, ранее сохранённый и проверяемый по digest контекст TVM, доказательство shard-блока и архив подписей соответствующего мастер-блока. Каталог сверенных строк строится из закреплённой копии исторических данных.

```sh
python3 scripts/capture_shard_batch.py --store /path/to/data \
  --boc full-shard-block.boc --context candidate.json --shard-proof shard-proof.json \
  --master-archive "$master_archive" --archive /path/to/batch --limit 30 --seconds 90
```

Сначала проверяются файловый и корневой хеши общего BOC. Для недостающего начального состояния запрашивается `get_account_state` на точном shard-предшественнике из `prev_ref`. Merkle-доказательство сверяет хеш аккаунта, LT и хеш последней транзакции с началом префикса. Если точное доказательство получить не удаётся, сборщик может взять BOC предыдущего мастер-блока при совпадении хеша состояния. Команда с `--limit 0` повторно проверяет сохранённые доказательства и TVM без запросов к провайдерам. `report.json` связывает каталог, состояния и финальность по digest, сохраняет неразрешённые префиксы и отдельно считает строки того же мастер-интервала, которые находятся вне выбранного shard-блока.

Оставшуюся очередь обрабатывает `capture_shard_history.py`. В архиве сохраняются digest очереди и исходных строк, маршруты транзакций, частичный результат и курсор между мастер-интервалами. Повторный запуск с теми же путями пропускает проверенные блоки и продолжает с сохранённых данных. Команда использует публичные TON RPC и запускается отдельно от чата.

```sh
python3 scripts/capture_shard_history.py --store /workspace/jury-analytics-current \
  --queue /workspace/jury-intermediate-proof/pending-master-intervals-after-top10.json \
  --archive /workspace/jury-intermediate-proof/queued-history --intervals 8 --seconds 240
```

В `status.json` счётчики относятся только к входной очереди. `newly_verified` считает добавленные результаты порции, `remaining` — строки без подтверждённого хеша кода, `missing_routes` — строки без shard-маршрута. Ошибки остаются видимы в `errors` и в контрольных точках блоков. Сетевой бюджет ограничивает запросы, после него завершается проверка полученного материала. При повторном сбое курсор даёт ход следующим интервалам. Для независимой проверки конкретного архива используйте `capture_shard_batch.py --limit 0` с BOC, контекстом и финальностью из его каталога.

Для массовой проверки этой очереди запускайте `capture_wallet_code.py`. Он импортирует уже закрытые shard-доказательства при первом запуске и подтверждает остальные состояния страницами до 100 транзакций кошелька. Один подписанный общий блок и Merkle-доказательство аккаунта закрепляют его последнюю транзакцию. Каждая сырая транзакция по хешу, LT и хешам состояния закрепляет предыдущую.

```sh
python3 scripts/capture_wallet_code.py --store /workspace/jury-analytics-current \
  --boundary /workspace/jury-boundary-proof/108169309 \
  --queue /workspace/jury-intermediate-proof/pending-master-intervals-after-top10.json \
  --shards /workspace/jury-intermediate-proof/queued-history \
  --archive /workspace/jury-intermediate-proof/account-code --pages 40 --seconds 180
```

Кандидат BOC собирается из проверенного формата кошелька, баланса JURY из журнала, предложенного TonAPI остатка TON и пересчитанной статистики хранения. Состояние принимается при точном совпадении с `state_update_new` из подтверждённой транзакции. Сборщик проверяет общую точку финальности один раз за запуск. Он проверяет хеши всех транзакций в странице и восстанавливает состояния целевых строк. В новых отчётах `targets_only` фиксирует область счётчика `exact`. Повтор с теми же путями продолжает от последнего сохранённого хеша и LT. [Сериализация аккаунта в TON](https://github.com/ton-blockchain/ton/blob/master/crypto/block/transaction.cpp) · [Словарь статистики хранения](https://github.com/ton-blockchain/ton/blob/master/crypto/block/account-storage-stat.cpp)

При сетевой остановке `retry_after_seconds` показывает рекомендуемую задержку до следующего обращения к тому же провайдеру. Повтор с `--provider toncenter-v2` использует отдельный официальный архив и тот же каталог контрольных точек. В этом режиме остаток TON для предыдущего состояния восстанавливается из входящей суммы, исходящих сумм и комиссий сырых транзакций. Результат также принимается только при полном совпадении хеша аккаунта. `--page-size` позволяет уменьшить размер ответа без смены очереди и архива.

Сверка локального архива проверяет digest каждой сохранённой страницы и отчёта, непрерывность до контрольной точки и соответствие целей исходной очереди. Она отдельно считает ещё не просмотренные строки и состояния, которые не удалось восстановить. Параметр `--fallback` сохраняет только вторую группу в формате входа `capture_shard_history.py`.

```sh
python3 scripts/reconcile_wallet_code_archive.py \
  --boundary /workspace/jury-boundary-proof/108169309 \
  --queue /workspace/jury-intermediate-proof/pending-master-intervals-after-top10.json \
  --archive /workspace/jury-intermediate-proof/account-code --fallback /path/to/shard-mismatches.json
```

Для каталога с архивом подтверждённых активаций `replay_wallet_intermediate.cjs` заново проверяет все BOC и сверяет результаты с сохранёнными. Сводка связывает проверенные файлы по digest. Сравнение владельцев при активации и на общей границе принимает именно этот результат повтора.

```sh
node scripts/replay_wallet_intermediate.cjs "$activation_archive" > activation-replay.json
python3 scripts/reconcile_wallet_owners.py --store /path/to/data --boundary "$folder" \
  --activations "$activation_archive" --replay-summary activation-replay.json
```

### Доказательства встречных транзакций из подписанных блоков

Укажите сохранённый архив финальности с `block.json` и `finality.json`, план встречных транзакций и отдельный каталог для BOC. Сборщик получает блоки, подписи и Merkle-пути через Toncenter v2. При повторном запуске он использует сохранённые ключевые блоки, транзакции и завершённые группы. Параметр `--transactions` принимает уже полученные партии Toncenter v3 с маршрутами хешей.

```sh
npm ci --prefix tools/ton-proof --ignore-scripts --no-audit --no-fund
anchor=/workspace/jury-boundary-proof/108169309
archive=/workspace/scratch/jury-toncenter-master-proof
python3 scripts/capture_signed_block_transactions.py \
  --plan research/wallet-agent-counterparts-1795940900.json \
  --anchor "$anchor" --archive "$archive" --seconds 180
node scripts/verify_signed_block_transactions.cjs "$anchor" "$archive"
python3 scripts/live_pipeline.py --store "$isolated_data_checkout" \
  --report "$archive/ledger-replay.json" --replay-only --signed-blocks "$anchor" "$archive"
```

`collection-status.json` считает скачанные блоки. `verified-inclusion.json` считает доказанные транзакции и сохраняет извлечённые из BOC хеши состояний и сообщения. Повтор журнала заново проверяет подписи, Merkle-пути и совпадение точных сообщений. Запись присоединяется при совпадении хеша предшественника, LT и хеша состояния с концом проверенной цепочки кошелька. План из примера относится к cutoff 1795940900. Его можно использовать на такой же или более поздней границе с проверенными исходными транзакциями.

Плановый recovery берёт `anchor` и `archive` из `data/continuation/v1/signed-blocks`. Повтор записывает `predecessor-work.json` с точными курсорами и недостающими хешами метаданных. Следующий запуск запрашивает остаток из очереди и фиксирует проверенные страницы до пересчёта журнала. В изолированной копии можно запустить этот этап отдельно.

```sh
python3 scripts/capture_signed_block_predecessors.py --archive "$archive" --seconds 35
```

Сетевые ошибки и остаток записываются в `predecessor-capture-status.json`. Перед добавлением в журнал проверяются сырые BOC и совпадение полей индексатора. На контрольном срезе из 549 строк в журнал вошли 69, для которых сохранённые страницы продолжили проверенный префикс.

Плановый сбор встречных транзакций разбирает до 40 сообщений за 80 секунд. Toncenter ищет хеши сообщений по двум направлениям пакетами. Для совпадений по одному кошельку TonAPI может вернуть несколько транзакций с одной страницы. Если нужного хеша на странице нет, сбор запрашивает его отдельно. Каждая новая запись проходит ту же независимую сверку и сохраняется отдельно. `counterpart-status.json` показывает число проверенных сообщений, остаток и причины остановки. Некорректные пакеты считываются по одному точному запросу на сообщение или транзакцию, что отражается в `batch_fallbacks`.

За проход `continuation_store.py` берёт до 20 обычных курсоров с сетевым бюджетом 90 секунд. Для кошельков на общем cutoff Toncenter возвращает последние транзакции группами. Для отсутствующего кошелька запрашивается отдельная транзакция. Незаконченная страница продолжает прежний cutoff и сверяется с ранее закреплённой транзакцией. Второй провайдер и проверки непрерывности остаются обязательны для всех страниц. В `status.json` видны число использованных пакетных результатов, подсказки из `ledger-repair.json`, реально сохранённые страницы и причина остановки.

`peer_prefix.py --activation-seconds 35` выделяет дополнительный бюджет на кошельки с полной цепочкой и пропущенным хешем кода при первом переходе в активное состояние. Этап повторяет исходную транзакцию в TVM с конфигурацией предыдущего мастер-блока. Чекпойнт `continuation/v1/peer-activations` хранит точный BOC полученного состояния с привязкой к странице и транзакции активации. При повторе без сети сверяются сохранённый хеш состояния, адрес кошелька, код JURY, владелец и мастер. Существующие доказательства активации и страницы кошельков сохраняются. `peer-status.json` сообщает остаток и ошибки, а общий конвейер сверяет число использованных доказательств.
