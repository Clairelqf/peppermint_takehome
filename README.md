# Reconciliation Service

Ingests the flat `documents/` pile, classifies every document to the right
**study · site · investigator** by its *contents*, models the entities in a relational store,
resolves the **six match-chains**, and exposes the reconciliation as a queryable HTTP API plus four
canonical answer files per study.

Self-check: **10/10 public-sample checks pass**, all four files structurally valid for all three
studies, and every study's dashboard **ties out** (`billed = collected + outstanding + holdback +
cash exceptions`).

```bash
make reconcile     # build the store from the extraction cache, resolve chains, write out/<study>/*.json
make validate      # prove the books balance: dashboard tie-out + bank-feed audit (exits non-zero on imbalance)
make run           # serve the reconciliation API on :8080
make selfcheck     # validate out/ + score against the public sample (10/10)
make test          # unit tests, one per hard case + invariants (18 tests)
# or, containerized:
docker compose up --build     # then:  curl localhost:8080/reconcile
```

No third-party Python packages — **stdlib only** (`sqlite3`, `http.server`, `csv`, `json`). Runs on a
clean machine with `python3` (3.8+). `make reconcile` needs **no network and no API key**.

---

## Architecture — extraction is cached, reconciliation is deterministic

The assignment is explicit that document *parsing* is not what's graded ("dropping them into any LLM
is completely fine"; some invoices are scanned images). So the pipeline has a hard boundary:

```
 documents/  ──(extract: vision/LLM, OFFLINE, once)──►  extraction/*.json   (committed cache)
                                                              │
   CSVs / emails / Slack (already text) ─────────────────────┤
                                                              ▼
                                      ingest → SQLite → classify → reconcile → emit/serve
                                      (deterministic, stdlib, no network — the GRADED core)
```

- **`extraction/`** holds one normalized JSON record per PDF (CTA budgets/rules, invoices,
  remittances, ClinCards), produced once by a vision model and **committed to the repo**. This makes
  `make reconcile` fully reproducible offline. Every dollar amount was transcribed verbatim and
  cross-checked (e.g. each invoice total equals its CTA `Billed (+OH)` line).
- **`service/`** is the real code: a relational model + a generic matching engine. The engine names
  no study, no CTMS, and no portal — every tenant/vendor specific (the cast of trials, the CTMS/portal
  column maps, the visit-name synonyms) is declarative data in `config.py`. A **fourth study or
  vendor is a config entry, not an engine change** (see *Extensibility* below).

This split is the honest one: the un-graded part (parsing) is cached; the graded part (model +
matching) is deterministic code you can read, test, and re-run.

## Data model (`service/schema.sql`)

A SQLite schema where **every entity and every chain is a queryable relation**. Surrogate keys are
stable and unique (`study:type:n` style); the *printed* invoice number is stored only as an attribute,
because it is reused across studies and is not a key.

```
study, cta_line                      ← the contract: per-visit prices, site fees, holdback/overhead/caps
document                             ← provenance + resolved scope for every ingested file
activity                             ← CTMS visit/procedure logs (RealTime / CRIO / Clinical Conductor)
invoice, invoice_line                ← site → sponsor bills (visit or site-fee)
remittance, remittance_line          ← payment advices (line-level, with holdback adjustments)
bank_txn, payment, portal_register   ← Plaid feed, the cash events, and Ledger Run / Ramp registers
autopay                              ← eClinicalGPS autopay register (ASCEND)
clincard, comm                       ← subject receipts; emails / Slack (free-text status signals)

chain_payment_remittance     (1) payment  → remittance
chain_invoice_payment        (2) invoice  → payment   (+ invoice_amount, amount_settled, status)
chain_invoice_activity       (3) invoice  → activities
chain_remittance_activity    (4) remittance→ activities (line-level allocation)
chain_activity_cta           (5) activity → CTA line   (+ amount, confidence)
entity_scope                 (6) every entity → study · site · investigator
exception, unbilled, unpaid, dashboard   ← the derived products
```

`emit.py` builds the four answer objects from these tables; `serve.py` answers HTTP queries from the
same builders, so the files and the live service can never disagree; `validate.py` runs the tie-out
and bank-feed invariants over the same store.

## Extensibility — a fourth vendor without touching the engine

The assignment stresses that each study uses a different CTMS/portal with a different column layout.
All of that lives as **declarative adapters in `config.py`**, and the ingest/reconcile code iterates
them generically — no per-vendor branches:

- `CTMS_ADAPTERS` — file name + column map (`subject`/`visit`/`date`/`status`/`procedure`) per CTMS.
- `PORTAL_ADAPTERS`, `AUTOPAY_ADAPTERS` — same idea for bill-pay and autopay registers.
- `VISIT_SYNONYMS` — free-text visit-name → CTA label, per study (with `__HEMA__`/`__NONE__` sentinels
  the engine understands).

Onboarding a fourth CTMS is a single new `CTMS_ADAPTERS` entry — proven by a unit test that loads a
brand-new vendor export through `load_ctms()` with only a config addition. Adding a study is one entry
in `STUDIES` (payor/portal aliases, subject prefix) plus its CTA in the extraction cache.

## How the six chains are resolved (`service/reconcile.py`)

The spine is: **bank deposit ↔ portal payment ↔ remittance → invoices → activities → CTA line.**
Order matters — remittances bind to deposits first, then invoices settle, then autopays reconcile
against the *remaining* deposits.

1. **activity → CTA** — normalize free-text visit names (`Screening Visit (incl. Ultrasound)` →
   `Screening+TVU`, `UNSCH Repeat Hematology ` → the per-procedure line) via a synonym table, then
   exact, then fuzzy token match. Confidence HIGH/MEDIUM/LOW; unscheduled visits with no CTA
   provision get `cta_amount: null` (not billable).
2. **invoice → activities** — match a visit invoice to its CTMS activity by subject + service date.
   Invoiced totals carry +25 % overhead, so we match on the *line*, never the dollar amount.
3. **payment → remittance** — match each remittance to the Plaid deposit with the same amount and
   date (payor name can differ — a Cordis advice settles a "Meridian" deposit).
4. **invoice → payment** — via remittance lines; `amount_settled` is what actually cleared.
   Site-fee invoices with no advice get a direct bank match. Holdback handling is below.
5. **remittance → activities** — allocate each remittance line to its invoice's activity (or to the
   invoice itself for site fees).
6. **entity → scope** — every entity tagged study · site · investigator (see Classification).

## Hard cases — how each is handled

| # | Case | Handling | Evidence in output |
|---|------|----------|--------------------|
| 1 | **Holdback ≠ shortfall** | `paid` vs `face × (1 − holdback)` compared *before* ever marking `partial`; withheld tracked separately | INV-002 $2 153.13 → settled $1 937.82, status **paid**; `holdback_withheld` $3 328.75 |
| 2 | **One payment, many invoices** | reconcile at remittance-line level, not payment level | R-001 ($7 354.69) splits across 4 invoices/activities |
| 3 | **Reused invoice numbers** | surrogate keys; printed number is an attribute only | INV-001 exists in HORIZON *and* NORTHSTAR as distinct entities; INV-100 ×3 |
| 4 | **Overhead vs contracted** | match activity→CTA on the *line*, not the amount | every invoice total = CTA `Billed (+OH)` |
| 5 | **Unbilled work** | CTMS activities with no invoice/autopay + a billable CTA line; corroborated by ClinCards | 7 HORIZON screenings, S-03-002 Visit 2, 2 ASCEND repeat-hematology draws |
| 6 | **Autopay never landed** | autopay authorized but no matching deposit → `unpaid` | AP-009 $523.10, AP-011 $418.75 |
| 6b | **Wrong-amount autopay** | deposit ≠ scheduled → **exception**, *not* unpaid | AP-006 deposited $627.55 vs $685.40 (short $57.85) |
| 7 | **Status only in comms** | comms scanned for "no partial pay / never deposited / came through at $X" and attached as evidence; they also resolve the autopay anomalies | INV-105 dispute (email + Slack); the ASCEND autopay states |
| 8/9 | **Wrong-tenant / mislabeled code** | classification is a weighted vote — subject + payor outvote a printed code | INV-021 prints `VTX-330-201` but is scoped to **HORIZON** (Meridian payor, S-12 subject, paid by LR-011) |

A note on discipline: `unbilled`, `unpaid`, and `exception` are kept strictly disjoint (over-reporting
is penalized). A holdback is neither; a wrong-amount autopay is an exception only; the duplicate
$685.40 Vantix deposit (`PL-N2`) and the stale 2023 Calyx deposit are recognized as **noise** and
excluded from collections — which is precisely what lets AP-006 resolve to the $627.55 deposit.

## Validation — the books must balance (`service/validate.py`, `make validate`)

The reconciliation is only trustworthy if it *closes*. Two invariants run after every reconcile
(also exposed at `GET /validate` and asserted in the test suite):

- **Dashboard tie-out.** Per study: `total_billed = total_collected + outstanding_ar +
  holdback_withheld + cash_exceptions`. Exceptions are split into **cash** (a wrong-amount autopay
  leaves a gap equal to its shortfall — counted here) and **compliance** (a cap breach on an invoice
  paid in full moves no extra cash — *not* counted), so the identity is exact. ASCEND's $57.85 gap is
  exactly the AP-006 shortfall; HORIZON and NORTHSTAR close to $0. Any unexplained residual fails the
  build instead of shipping silently.
- **Bank-feed audit.** Every positive deposit that scopes to a study by payor must reconcile to an
  invoice or autopay. The leftovers are surfaced and classified — `duplicate` (`PL-N2`, the second
  $685.40 Vantix deposit on 2026-01-15), `stale` (the 2023 Calyx $4,200, no live obligation), or
  `unexplained` (zero today). This is the automated form of "go through the bank-feed amounts that
  don't match the scheduled autopay."

```
$ make validate
  [✓] MRD-204-017  billed 98428.29 = collected 82037.94 + AR 13061.60 + holdback 3328.75 + exc 0.00
  [✓] VTX-330-201  billed 21093.40 = collected 20093.70 + AR  941.85 + holdback    0.00 + exc 57.85
  [✓] CLX-115-300  billed  8806.30 = collected  8806.30 + AR     0.00 + holdback    0.00 + exc 0.00
  [duplicate ] PL-N2  2026-01-15   685.40  VANTIX BIOSCIENCES
  [stale     ] BT-N2  2023-06-30  4200.00  Calyx Pharma
  VALIDATION: PASS — 3/3 studies balanced, 2 deposit(s) flagged (0 unexplained)
```

**Robustness of the matching.** Deposit selection is deterministic — closest date on/after the
obligation, ties broken by `txn_id` — so duplicate amounts on near dates resolve the same way every
run and the surplus is left for the audit, never silently absorbed into collections. Wrong-amount
autopays are caught from the **bank feed itself** (an off-schedule payor deposit near the visit, not
matching any scheduled amount but within band of this visit's price), with the comms as corroboration
rather than the sole signal — so the detection survives a study whose anomaly isn't spelled out in an
email.

## Classification (`service/classify.py`)

Each entity is scoped by a weighted vote over independent content signals:
**subject-id prefix (S-12/S-33/S-03, weight 3)**, **payor/CRO/portal name (weight 3)**, **printed study
code (weight 1)**. Site + investigator are deliberately *not* used to disambiguate, because HORIZON
and ASCEND share site **ARP-12** and PI **Elena Park** — so a printed code can never outvote the
corroborated pay-chain. Filenames are never trusted.

## Results (vs the public sample / hand-derived ground truth)

| | HORIZON | ASCEND | NORTHSTAR |
|---|--:|--:|--:|
| total_billed | 98 428.29 | 21 093.40 | 8 806.30 |
| total_collected | 82 037.94 | 20 093.70 | 8 806.30 |
| outstanding_ar | 13 061.60 | 941.85 | 0.00 |
| holdback_withheld | 3 328.75 | 0.00 | 0.00 |
| unbilled_estimate | 17 615.01 | 224.80 | 463.75 |
| exceptions | 1 | 1 | 0 |

## Design decisions & assumptions

- **SQLite over Postgres** — a real relational schema with zero infra; rebuilt from the cache each run,
  so it's disposable and reproducible. The provided Postgres is left available but unused.
- **`total_billed` = billed intent**, not cash — it includes authorized autopay scheduled amounts even
  when unpaid (the ASCEND sample proves this).
- **`outstanding_ar` = Σ of the `unpaid.json` items**, keeping AR consistent with the unpaid product.
- **Exceptions** = cap breaches + wrong-amount payments (the clearest anomalies). Disputes are carried
  as evidence/notes rather than double-counted, to keep the buckets disjoint.
- **`avg_days_to_payment`** is computed over settled *invoices* (invoice_date → deposit date).
- Reference "today" for ageing is `2026-06-25` (override with `RECON_TODAY`).

## What I'd build next

- **Live extraction path**: a `service/extract/` adapter that calls a vision model when
  `ANTHROPIC_API_KEY` is set and writes the same cache, so new documents flow in without manual steps
  (the deterministic engine is unchanged).
- **Confidence-scored review queue**: build on the existing bank-feed audit + MEDIUM/LOW match
  surfacing into a triage UI — the `unexplained` deposit bucket and any `partial`/MEDIUM rows become a
  human's worklist.
- **Holdback-release tracking** (released at study close) and partial-payment schedules.
- **More invariants**: the tie-out and bank-audit are in; next is a per-dollar trace (every settled
  dollar maps to exactly one billed item) and a schema-migration story as new vendors arrive.

## Time spent

About a focused day end-to-end: ~2 h extraction + verification, ~3 h data model and matching engine,
~2 h hard-case correctness and tests, ~1 h the HTTP service, packaging, and this write-up.

## Layout

```
service/      schema.sql · config.py · db.py · ingest.py · classify.py · reconcile.py · emit.py · validate.py · serve.py · cli.py · pipeline.py
extraction/   committed normalized JSON cache (one file per source PDF) + _SCHEMA.md
tests/        test_reconcile.py (one assertion per hard case + tie-out / bank-audit / vendor invariants)
out/          the four canonical answer files per study (produced by `make reconcile`)
PLAN.md       the working plan + self-review
```

`config.py` carries all tenant/vendor data (studies, CTMS/portal/autopay adapters, visit synonyms,
exception taxonomy); `validate.py` holds the tie-out + bank-feed invariants.
