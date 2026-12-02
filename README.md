# OMAI — Virtual Warehouse Manager

OMAI coordinates EMJIEM warehouse and store stock (Garmin, Tanita, Primus equipment, parts, detergents, display
units, LONDRY supplies): it tracks every movement, compares SAP Business One, 1C and Billz with physical evidence,
schedules counts, assigns work and follows exceptions to closure. Built to the *OMAI Virtual Warehouse Manager — IT
team task and build specification*, in the same style as `emjiemai/mgmg-agents` (the company's system) and
`emjiemai/AIPRO`: **its own Telegram bot, its own service and database, people and roles from mgmg-agents.**

**OMAI plans and checks; people do the physical work.** Otabek and site staff receive, scan, move, inspect and
count. OMAI reports what is *verified*, what is *pending* and what is *unknown* (stale sources are shown as such).
It never writes off stock, approves credit, disposes of goods, disciplines staff or makes purchases.

## 1. How people use it — the bot @mgmomaibot

There are **no logins, PINs, web admin page or shell steps** (02.12.2026, the owner: «we have admin panel, we are
gonna use it from there»):

1. **Access is given in the company's Admin Bot.** A person registers in OPS Manager Bot as usual; the admin opens
   `/xodimlar` → the person → **🏬 OMAI** and picks the role: омборчи / дўкон масъули (with the SAP warehouse),
   текширувчи, менежер, бухгалтер, раҳбар, IT — or «⛔ OMAI'сиз». By default the Director is «раҳбар», Омбор is
   «омборчи» at 01, IT is «IT»; nobody else has access until given a role. Approving roles (менежер, бухгалтер,
   раҳбар) → the Director is told, with ⛔ to take it back. The person is pointed to @mgmomaibot in OPS Manager Bot.
2. **They open @mgmomaibot and send /start.** OMAI knows them by their Telegram account (it reads mgmg's people every
   15 minutes and at once for an unknown account) and shows buttons for their role:

| Role | Buttons under the message box |
| --- | --- |
| омборчи, дўкон масъули | 📋 Топшириқларим · 🧾 Иш саҳифаси · ❓ Ёрдам |
| текширувчи | 📋 Топшириқларим · 📦 Санашлар · 🧾 Иш саҳифаси · ❓ Ёрдам |
| менежер | 📋 · 📦 Санашлар · ✍️ Тасдиқлаш · 🏬 Омборлар · 📊 Ҳолат · 🧾 · 👥 Уланганлар · ❓ |
| раҳбар | the manager's + 🚚 Чиқариш |
| бухгалтер | ✍️ Тасдиқлаш · 🚚 Чиқариш · 📊 Ҳолат · 🧾 · ❓ |
| IT | 📊 Ҳолат · 👥 Уланганлар · ❓ (counts only, no stock figures) |

3. **Everything else in words** (`omai/agent.py`): «010-02810-10 нечта бор?», «Fenix 8 қаерда?», «санаш қандай
   кетяпти?», «01 да санаш бошла», «тасдиқлаш керак нарсалар». The AI (OpenRouter, providers that don't keep or train
   on prompts) only picks one of **that person's** actions; the code does every look-up and every number. Without an
   AI key the same works by keywords.
4. **Forms open inside Telegram** (Mini App, signed in by the Telegram account — `omai/webapp.py`): the blind count,
   receiving, shelving, the checker's review, corrections; «📈 Раҳбар саҳифаси» for managers. The bot's menu button
   «OMAI» opens the work page too. Opened in a plain browser, the page only says to open it from the bot.

### The manager's steps — taps, not commands (`🏬 Омборлар`)

| Step | In the bot |
| --- | --- |
| Hand a warehouse to OMAI | 🏬 → ⚪ 01 → «🔄 OMAI'га ўтказиш» → ✅: OMAI's book starts from SAP's stock there; staff scans rule it from then on (refused when SAP is stale) |
| Start a count | 📦 Санашлар → «➕ Санаш бошлаш» (or «01 да санаш бошла»): warehouse → who counts → who checks (not the counter) → deadline. The first count is the baseline (by item, whole warehouse); later ones the cycle counts due |
| Shelves | 🏬 → 🟢 01 → «🗄 Жавон қўшиш» → type `G01-G20 FLOOR` |
| Put the counted stock on shelves | 🏬 → 🟢 01 → «📥 Жойлаштиришни бошлаш» → who (after the count closes) |
| Decide a correction | ✍️ Тасдиқлаш → ✅ / ❌, then «▶ Бажариш» (not your own request, not a count you took part in) |
| Release a customer order | 🚚 Чиқариш → ✅ / ❌ (accountant, owner) |
| Accept finished work | 📋 → «✋ Қабул кутмоқда» → ✅ Қабул / ↩ Қайтариш |

Staff: a task arrives with ▶ Бошлаш · 🆘 Ёрдам керак · ⚠ Муаммо · ✅ Топшириш (a form task opens the page; a check is
confirmed with one tap). 🆘 / ⚠ ask for one line and pass it to the manager.

### The work page's forms (Mini App)

| Form | Who | What |
| --- | --- | --- |
| Blind count | the counter | codes and names, no quantities; 0 = counted empty, blank = not counted; **📥 Excel шакл / 📤 Excel юклаш** (the same blind form as a file — downloading or uploading it starts the count) |
| Receiving | the lead | what arrived, good and damaged separately (blind: shortages are found by the server) |
| Shelving | staff | item + shelf + quantity per scan |
| Picking + handover | the lead | per order line: shelf (suggested, oldest first), quantity or serials → «Тердим»; then who received it → «Топширдим». While SAP / Billz are stale the handover is blocked and the managers get «🔓 Рухсат» in the bot (manual release for 2 hours, this order only — a name typed in the form is never enough) |
| Transfer send / receive | source / destination | send: shelf + quantity; receive: blind, good and damaged separately; the rest stays in transit, flagged |
| ➕ Янги → 🚚 Кўчириш яратиш | custodian, manager, owner | from (an OMAI warehouse), to, `артикул миқдор` lines → a task for the source's lead |
| ➕ Янги → ↩ Қайтаришни қабул қилиш | staff, custodian, manager, owner | the original document (must be in OMAI), item, quantity, serial → quarantine; an inspection task; managers decide in the bot (✅ сотувга / ❌ шикастланган) or on the page |
| ➕ Янги → 🔧 Техникка бериш | staff, custodian, manager, owner | item, shelf, quantity, serial → a technician / rented-out place (15, 16) with the day it comes back (a task reminds) |


## 2. What runs, and when (Asia/Tashkent)

| When | What | Code |
| --- | --- | --- |
| every movement | validate the scan; refuse wrong serials, unavailable stock, frozen bins | `omai/warehouse.py`, `omai/ledger.py` |
| every 5 min | reminders (one before, one after the deadline, inside shifts) and manager escalation; send the outbox | `omai/tasks.py`, `omai/notify.py` |
| every 15 min | people from mgmg; the SAP warehouses exist; SAP (from mgmg's database), Billz, 1C; system mismatches, old holds, overdue transfers and receipts; recovery task to IT when a critical source is stale | `omai/routine.py`, `omai/people.py`, `omai/connectors/` |
| 09:00 | opening, access and hazard checks → the person responsible for each place (only places that have one) | `routine.opening` |
| 09:15 | assign receiving, put-away, dispatch and due counts | `routine.assign` |
| 11:00, 15:00 | progress review to each person | `routine.progress` |
| 17:30 / 17:50 | reconcile movements; closing check and one short digest to managers / the owner | `routine.reconcile_day`, `routine.closing` |
| Mon 08:30 | ageing facts and risks (slow, dead, excess, expired, damaged) → AIPRO | `insights.send_ageing_to_aipro` |

Each scheduled slot is keyed (`jobs` table): a restart never runs a slot twice; a failed slot is retried. At start
the service creates missing tables and columns itself, the SAP warehouses, reads the people, and points the bot here.

## 3. How it fits together

```
 Admin Bot /xodimlar ─▶ mgmg-db employees.omai_role ┐
 SAP gateway PC ─push─▶ mgmg-api ─▶ mgmg-db ─────────┼─read-only (omai_reader, omai_feed.*)─▶ omai-api ─▶ omai-db
 1C OData (GET only) · Billz (read) ─────────────────┘                                          │  (ledger, counts,
 People ◀──▶ @mgmomaibot ◀──webhook──▶ omai-api: bot, Mini App pages, schedule ──────────────────┘   tasks, approvals)
```

### The stock rules (`omai/ledger.py`)

* Stock is never an editable number: a balance is the sum of **movement lines**. A position is
  location × bin × SKU × serial/batch × **condition** (saleable / damaged / quarantine / expired) × **ownership**
  (own / customer / consignment).
* Every movement has a unique **idempotency key** — the same SAP, 1C or Billz event processed twice, or a failed
  sync retried, changes stock once. A `shared_ref` links one event mirrored in two systems.
* **Authority per location** (`Location.movement_source`): only one system books movements for a location
  (`omai` = staff scan there, `sap`, or `billz`); the others are *compared* (`external_balances`), so a store sale in
  Billz and the same sale in SAP never count twice. Conflicting balances raise an exception — never an average.
* **Transfers**: source → `TRANSIT` (bin = transfer id) → destination only on the destination's scan. Units are
  never available in two places. Partial receipts leave the rest in transit, flagged.
* **Available** = saleable own on-hand − active allocations. Allocations are a separate table (a subset of stock).
* Planned arrivals (POs, `expected_receipts`) are never stock; physical arrival is separate from ERP posting.

### Counting (`omai/counting.py`)

Count ID, SKU/bin list (zero-stock bins included as “should be empty” lines; unlisted goods can be added),
counter ≠ checker, deadline → cutoff timestamp (optional freeze) → **blind form** (no expected quantities) →
compare with the ledger **at the cutoff** (event time, so sales during the count and backdated postings land
correctly) → material difference or serial mismatch → **independent recount** (not the first counter; both results
kept, never averaged) → confirmed variance → investigation hints (late postings, other locations, other systems,
units) → cause + corrective task → **approval** (not the requester, not a counter, within the role's written limit,
bound to the exact payload hash) → posting with the separate SAP posting user → close → next date from the
accepted count (A weekly, B monthly, C quarterly; original deadlines kept).

On the work page (30.11): when the counter submits, the count is compared with the book at once and the checker gets
a Telegram note (counts only). The checker's **Санашлар** list → **Кўриб чиқиш**: lines still to be (re)counted show
neither the book nor earlier answers; the recount is the checker's task (its form is blind). Two agreeing counts show
book, both answers and the difference → cause → **Тузатишни сўраш**. Approvers (manager / accountant / owner) see
**Тасдиқлаш**: approve or refuse — not their own request, not a count they took part in — then **Бажариш** books the
correction in OMAI (accounting enters the SAP document). When every line is matched or corrected: **Санашни ёпиш**.

### Who may do what

| Role | Can |
| --- | --- |
| staff (омборчи), custodian (дўкон масъули) | scan, receive, move, count; own tasks and own warehouse's stock (no costs) |
| checker | independent recounts, evaluate counts, record causes, request corrections |
| manager | approve within `ADJUSTMENT_LIMIT_MANAGER` (`omai/config.py`), accept work, approve returns to sale, warehouse steps |
| accountant | approve within `ADJUSTMENT_LIMIT_ACCOUNTANT`; release orders |
| owner | everything; receives owner-decision exceptions |
| it | status, who is connected, recovery tasks — no stock figures |

Nobody approves their own adjustment; costs and values are shown only to manager / accountant / owner. Roles are set
in mgmg-agents' Admin Bot only.

## Connections

| System | How | Code |
| --- | --- | --- |
| SAP Business One | **Now:** read from mgmg's database every 15 min as `omai_reader` (`scripts/mgmg_reader.sql`, `MGMG_SAP_READER_URL`): SAP's item list, latest stock picture and open sales orders (→ dispatch orders «SAP <DocNum>», waiting for release; 27.11) and stock movements (45 days; at a warehouse OMAI runs, SAP's receipts / transfers in → expected arrivals «SAP кирим / кўчириш <DocNum>» with a receive task and a blind receive form; transfers / goods issues out → checked against the staff's scans, `sap_out_unscanned`; 30.11); freshness = the gateway's last push. | `omai/connectors/mgmg_feed.py` |
| SAP (other way, off) | The office SAP gateway's push script (mgmg-agents `scripts/sap-gateway-push/push-ar-aging.ps1`, `$OmaiHost`) sends the rows of `stock_value`, `goods_receipts`, `stock_transfers`, `inventory_moves` to `POST /sap/data/{kind}` (header `X-Omai-Secret: $SAP_PUSH_WEBHOOK_SECRET`) — SAP's HANA column names as they are. A complete `stock_value` push zeroes what SAP no longer lists; cancellation documents undo their original. No serials / batches, deliveries or returns from the gateway yet. OMAI never posts to SAP. | `omai/connectors/sap_b1.py` |
| 1C | OData, GET only; compared, never booked. This 1C has no trade stock register: stock = `AccountingRegister_Хозрасчетный/Balance` `КоличествоBalance` on accounts 29xx / 10xx / 28xx (`ONEC_STOCK_ACCOUNTS`), item and склад read from the subconto by type. Item → OMAI by `Item.onec_ref`, else 1C «Артикул» = SAP `ItemCode`; склад by `Location.onec_ref`. Chart and catalog kept 30 min. | `omai/connectors/onec.py` |
| Billz 2.0 | `/v1/auth/login`, `/v1/product-general-table` by position, one day per call (sales, returns → quarantine). Stock: `/v2/products` → `shop_measurement_values` (checked live 23.11.2026: 1451 products, `active_measurement_value` per shop). | `omai/connectors/billz.py` |
| Release approval | the accountant / owner (CASH's role) approves in the bot («🚚 Чиқариш») | `omai/telegram_bot.py`, `POST /orders/{ref}/release` |
| AIPRO, MIYA | rows in the shared `outbox` table (channel `aipro` / `miya`) for those agents to read — minimum data | `omai/notify.py` |
| Telegram | **OMAI's own bot @mgmomaibot** (`OMAI_TELEGRAM_BOT_TOKEN`, on the OMAI service only): keyboards, tasks, button flows, the Mini App pages. The Admin / OPS Manager bots belong to mgmg-api: their tokens are refused. | `omai/telegram_bot.py`, `omai/notify.py` |
| People | mgmg-agents: `omai_feed.people()` — whoever is registered in OPS Manager Bot, with the OMAI role the admin set on Admin Bot /xodimlar | `omai/people.py` |
| AI (questions in words) | OpenRouter (`OPENROUTER_API_KEY`, `OMAI_AI_MODEL`): picks the action only; no key = keywords | `omai/agent.py` |

## 4. Test it (three Telegram accounts)

1. **Admin Bot** (`/xodimlar`): account A — «раҳбар» (the second Director account already is, by its role); account B —
   «омборчи», warehouse 01; account C — «текширувчи». Each person gets a note in OPS Manager Bot.
2. Each account opens **@mgmomaibot** → `/start` → their buttons appear.
3. A (раҳбар): 🏬 Омборлар → 🟢 01 → «🗄 Жавон қўшиш» → `G01-G05`; then 📦 Санашлар → «➕ Санаш бошлаш» → 01 → B → C →
   «Эртага 18:00». (01 is already OMAI's since 24.11; another warehouse: «🔄 OMAI'га ўтказиш» first — needs fresh SAP.)
4. B: the task arrives → ✅ Топшириш → the blind form (codes and names, no quantities) → counts → «Санашни топшириш».
5. C: gets «санаш топширилди» → 🔎 Кўриб чиқиш: differences → recount task → cause → «Тузатишни сўраш».
6. A: ✍️ Тасдиқлаш → ✅ → «▶ Бажариш»; C: «Санашни ёпиш».
7. Questions in words from each account: «010-02810-10 нечта бор?» (B sees only 01), «санаш қандай кетяпти?» (A, C).
8. A: 📊 Ҳолат, 👥 Уланганлар; 🧾 → «📈 Раҳбар саҳифаси».

Note: SAP data is as fresh as the gateway PC's push (stopped since 27.11.2026 16:44 — the task must be reinstalled
on the gateway PC); «OMAI'га ўтказиш» is refused while SAP is stale; counting 01 works anyway.

## 5. Settings (omai-api on Render, `render.yaml`)

`DATABASE_URL` (OMAI's own database), `ENVIRONMENT=production`, `TZ`, `DRY_RUN`, `OMAI_TELEGRAM_BOT_TOKEN`,
`MGMG_SAP_READER_URL` (omai_reader on mgmg-db — SAP data **and people**), `ONEC_ODATA_URL` / `ONEC_LOGIN` /
`ONEC_PASSWORD`, `BILLZ_SECRET_TOKEN`, `SAP_PUSH_WEBHOOK_SECRET` (the other way, off), `OPENROUTER_API_KEY`
(questions in words; empty = keywords). Optional: `OMAI_AI_MODEL` (default `google/gemini-3.8-flash`),
`OMAI_AI_FALLBACK_MODELS`, `OMAI_AI_DAILY_LIMIT` (400). `RENDER_EXTERNAL_URL` is set by Render (the bot's webhook
and the Mini App address). Read-only look at the Render setup: `python -m scripts.render_check omai` (variable names
only). The read-only functions on mgmg-db: `scripts/mgmg_reader.sql` (installed; re-run only when it changes).

## 6. Develop

```bash
uv venv .venv && uv pip install -r requirements.txt --python .venv/bin/python
.venv/bin/python -m pytest -q
```

To try the bot on a laptop: a **test** bot from @BotFather in `.env` as `OMAI_TELEGRAM_BOT_TOKEN` (never the
production bot: the polling loop refuses a bot that has a webhook), `MGMG_SAP_READER_URL` for people, then
`.venv/bin/python -m omai.telegram_bot`. The Mini App pages need https, so on a laptop forms open as plain links.

## Acceptance tests (`tests/test_acceptance.py`)

1. Receive 10 against 12 → 10 received, 2 outstanding; damaged quarantined.
2. Transfer 5 → source −5 once, transit 5, destination +5 only on receipt; company total constant.
3. The same SAP / 1C / Billz event twice → one change; retries don't duplicate.
4. Book 10, blind count 8 → independent recount, investigation; no silent adjustment.
5. Sale during a count and a backdated posting reconcile to the cutoff.
6. Wrong serials, missing release, unavailable stock blocked; returns, cancelled allocations, zero vs blank.
7. Missed task → reminder and escalation; accepted evidence stops reminders; shift boundaries.
8. Outage → stale data, blocked release, recovery task, manual fallback; costs hidden; no self-approval;
   scheduled slots survive restarts.

## 7. Still to do before go-live

* 1C: link each location to its 1C склад (four linked on 24.11: 01, 07, 09, 13); finance confirms
  `ONEC_STOCK_ACCOUNTS` and fixes the «Артикул» of items that don't carry the SAP code.
* SAP: serials / batches, deliveries and returns need new gateway tools (+ HANA SELECT grants).
* Camera/sensor counting and ML ranking are not built: rule-based controls first, as the spec says.

## 8. Change log (newest first)

| Date | What changed |
| --- | --- |
| 2026-12-02 | **The rest of the work-page forms:** picking + handover (the manual release while data is stale is granted by a manager in the bot, `warehouse.grant_fallback` — no longer by a name in the form), transfer send / blind receipt / create, return intake + inspection (managers decide in the bot), goods to a technician, the count as Excel (blank blind form to download, filled one to upload). Endpoints `/orders/{ref}/form`, `/transfers/{id}/form`, `/places`, `/returns/open`, `/technician/issue`, `/counts/{id}/form.xlsx`. |
| 2026-12-02 | **Like the company's system** (the owner): people and roles from mgmg-agents' Admin Bot (`omai/people.py`, `omai_feed.people()`); no /login, PINs or web admin page (`/admin`, `scripts/setup`, `demo`, `rehearsal` removed); the work pages are Telegram Mini Apps signed in by the Telegram account (`omai/webapp.py`); the manager's steps are bot taps instead of Render Shell scripts (`omai/master.py`: warehouses exist by themselves, switch to OMAI, start a count, shelves, shelving; `load_master` / `count_day` removed); approvals and order releases as bot cards; finished work accepted in the bot; questions in words (`omai/agent.py`, OpenRouter picks the action, code answers; keywords without a key); opening / closing checks only for places with a responsible person (240 unassigned ones cancelled); a person who never opened the bot isn't retried 8 times; new columns added by themselves at start. |
| 2026-11-30 | Count review on the work page; SAP movements at OMAI-run warehouses → receive tasks; rehearsal (removed 02.12). |
| 2026-11-27 | SAP open sales orders → dispatch orders «SAP <DocNum>» waiting for release (`omai_feed.sap_orders`). |
| 2026-11-24 | SAP from mgmg's database (`omai_reader`); 01 switched to OMAI (opening from SAP). |
| 2026-11-23 | Backend gaps: SAP gateway rows, 1C accounting register, own bot, Uzbek Cyrillic. First version. |
