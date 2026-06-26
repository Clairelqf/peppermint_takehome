# Implementation Plan — Reconciliation Service

> Working plan for the SWE take-home. Captures the task, the data model, the reconciliation
> logic per study, the hard-case handling, and the build phases. Reviewed/refined in §8.

## 1. What we must deliver (and how it's graded)

A **service** that ingests the flat `documents/` pile, classifies every document to the right
study·site·investigator, models the entities, resolves **six match-chains**, and emits four
**canonical answer files per study** under `out/<study>/`:

| File | Content |
|---|---|
| `chains.json` | the 6 chains (payment→remittance, invoice→payment, invoice→activities, remittance→activities, activity→CTA, entity→scope) |
| `dashboard.json` | billed, collected, outstanding AR, holdback withheld, unbilled estimate, exceptions count, avg days to payment |
| `unbilled.json` | work with evidence it happened but never invoiced |
| `unpaid.json` | invoices sent / autopays expected that never landed in the bank |

Grading: **40%** correctness vs hidden ground truth, **30%** code/model/design, **30%** day-3
walkthrough of the hard cases. Files **must be produced by the service** (`make reconcile`),
not hand-authored. Money = JSON number (2dp); dates ISO; IDs = our stable surrogate keys,
consistent across all four files; genuine unknowns = `null` + a `notes`/`reason`.

The three studies (use these exact slugs):

| Study code | Protocol | slug | CTMS | Portal | Payor/CRO | Character |
|---|---|---|---|---|---|---|
| `MRD-204-017` | HORIZON | `study-01-horizon` | RealTime | Ledger Run | Meridian / Cordis | large, messy, 10% holdback |
| `VTX-330-201` | ASCEND | `study-02-ascend` | CRIO | eClinicalGPS | Vantix | autopay per-visit |
| `CLX-115-300` | NORTHSTAR | `study-03-northstar` | Clinical Conductor | Ramp | Calyx | small, clean |

## 2. Key architectural decision — extraction is cached, reconciliation is deterministic

The assignment says explicitly: *"We are NOT testing document parsing… dropping them into any
LLM is completely fine and expected"* and *some invoices are scanned images → use a vision model*.

**Decision:** a two-stage pipeline with a hard boundary.

```
documents/  ──(extract: LLM/vision, offline)──►  extraction/*.json   (committed cache)
                                                       │
                                          (ingest: deterministic, stdlib)
                                                       ▼
                                                SQLite store  ──► reconcile engine ──► out/ + HTTP API
```

- **Stage A — Extraction (offline, LLM/vision).** Each raw document → one normalized JSON record
  (`extraction/<docid>.json`). Done once with a vision model (the scanned invoices have no text
  layer). The normalized records are **committed to the repo** as a cache.
- **Stage B — Service (deterministic, no network, stdlib-only).** Loads the cache → SQLite →
  classifies → reconciles → serves/writes. Runs on a clean machine with **no API key** and is
  fully reproducible. The graded logic (model + matching) lives entirely here.

This is the honest, defensible split: parsing (not graded) is cached; the model and matching
(graded) are real code. The README will state this plainly. An optional `--live-extract` path
(calls the Anthropic API if `ANTHROPIC_API_KEY` is set) shows how live extraction would work, but
the default `make reconcile` never needs it.

**Stack:** Python 3 + **SQLite** (stdlib `sqlite3`) + stdlib `http.server`. No pip installs →
"runnable on a clean machine with one command." SQLite gives a real, queryable relational schema
(what they're evaluating) with zero infra. Postgres/docker-compose remain available but optional.

## 3. Data model (SQLite schema)

Entities (each row carries a stable surrogate `id` and a resolved `study_id`/`site_id`/`investigator`):

- `study`, `site`, `investigator`
- `cta` (one per study) and `cta_line` (visit_label, procedure, amount, plus rule columns:
  holdback_pct, overhead_pct, payment_terms, caps, screen-failure terms) — **source of truth for prices**
- `activity` (subject, visit_label, procedure, service_date, source CTMS, status) — from CTMS exports + autopay register
- `invoice` (number-as-printed, face_amount, invoice_date, service_date, subject, payor, kind=visit|site_fee) and `invoice_line`
- `remittance` (ref, payor, method, payment_date) and `remittance_line` (invoice_ref, subject, gross, adjustment, paid)
- `payment` (portal reference LR-/RAMP-/AP-, method, amount, date) and `bank_txn` (Plaid row: date, name, amount, txn_id)
- `autopay` (autopay_id, subject, visit, scheduled_amount, status)
- `comm` (email/slack: from, to, date, subject, body) — free-text signal
- `clincard` (subject, date, amount) — subject reimbursement; corroborates a visit happened

Link/chain tables (populated by the engine, queried by the API and dumped to `chains.json`):

- `payment_remittance(payment_id, remittance_id)`
- `invoice_payment(invoice_id, payment_id, invoice_amount, amount_settled, status, notes)`
- `invoice_activity(invoice_id, activity_id)`
- `remittance_activity(remittance_id, activity_id, invoice_id, amount_allocated)`
- `activity_cta(activity_id, cta_line_id, cta_visit_label, cta_amount, match_confidence, notes)`
- `entity_scope(entity_type, entity_id, study_id, site_id, investigator)`
- `exception(study_id, kind, ref_id, detail)` — cap breach, wrong-amount autopay, dispute…

Surrogate-key scheme: `STUDY:TYPE:n` (e.g. `h:inv:002`), so reused printed numbers (INV-001 in
two studies, INV-100 three times) never collide. The printed number is stored as an attribute,
never used as a key (hard case #3).

## 4. Classification — scope every document by content, not filename

Pipeline per document, using content signals (study code, sponsor/CRO/payor, subject-id prefix,
site number, CTMS vendor):

1. **Subject-id prefix** is the strongest signal: `S-12-*`→HORIZON, `S-33-*`→ASCEND, `S-03-*`→NORTHSTAR.
2. **Payor/portal:** Meridian/Cordis/Ledger Run→HORIZON; Vantix/eClinicalGPS→ASCEND; Calyx/Ramp→NORTHSTAR.
3. **Study/protocol code** printed on the doc — used, but **overridable** by the pay-chain evidence.
4. **Bank lines** (no study on them): scope by payor name + match to a payment/remittance, then inherit that study.

**Hard case #9 (mislabeled code) & #8 (wrong tenant):** when the printed code disagrees with the
corroborated pay-chain (remittance→payment→bank) and the activities billed, trust the corroborated
evidence. Implemented as a confidence-ranked vote; a single printed field cannot outweigh the chain.
The NORTHSTAR sample warns of a Meridian invoice that must NOT be scoped to NORTHSTAR — caught by
payor=Meridian + S-12 subjects → HORIZON.

## 5. Reconciliation engine — the six chains + derived products

General flow per study:

1. **activity → CTA:** normalize free-text visit names (`Screening Visit (incl. Ultrasound)`,
   `V1`, `Unsch Repeat Hematology`) to CTA visit labels; attach `cta_amount`. Confidence HIGH on
   exact label, MEDIUM on fuzzy/overhead, LOW/`null` for admin/log-only or no provision (unscheduled
   with no CTA line → not billable).
2. **invoice → activities:** match invoice subject+service_date+visit to CTMS activities. Invoiced
   total may carry +25% overhead, so match on the **visit/line**, not the dollar amount (hard case #4).
3. **payment → remittance:** portal payment ref (LR-xxx) ↔ remittance that names it ↔ bank deposit
   (same amount+date+payor). One payment may carry many remittance lines / invoices (hard case #2).
4. **invoice → payment:** via remittance lines. `amount_settled` = what actually cleared toward the
   invoice. **Holdback (hard case #1):** if `paid ≈ face × (1 − holdback_pct)` → status `paid`
   (paid-in-full per terms), withheld amount tracked separately, **not** a shortfall.
5. **remittance → activities:** allocate each remittance line to the activity its invoice billed.
6. **entity → scope:** every entity tagged study·site·investigator (from §4).

Derived products:

- **dashboard:** `total_billed` = Σ reconciled invoice face amounts (+ Σ authorized autopay
  scheduled amounts for autopay studies); `total_collected` = Σ cash actually received (bank,
  net of holdback/fees); `outstanding_ar` = billed − collected for genuinely open items;
  `holdback_withheld` = Σ withheld; `unbilled_estimate` = Σ CTA value of unbilled work;
  `exceptions_count`; `avg_days_to_payment` = mean(payment_date − invoice_date) over settled invoices.
- **unbilled:** activities with CTMS/ClinCard evidence but no invoice (hard case #5). Corroborate
  with ClinCard receipts (watch the typo'd subject id — `S-19-039`→`S-12-039`).
- **unpaid:** invoices sent with no remittance/no matching bank deposit (`sent_not_paid`), and
  autopays authorized but never deposited (`autopay_no_deposit`, hard case #6). **Discipline:** a
  wrong-amount autopay is an *exception*, not unpaid; a holdback is not unpaid (over-reporting is
  penalized).

### Known per-study anchors (from CSVs, comms, and public sample — to verify during extraction)

**HORIZON:** 10% holdback (seen on every Ledger Run line). INV-002 $2,153.13 → paid $1,937.82 =
in-full. **Unpaid:** INV-105 pharmacy maintenance **$13,061.60** — email 2026-05-19 (no partial
pay, under review) + slack 2026-06-02 (only open item) → `outstanding_ar = 13,061.60`. **Unbilled:**
S-12-037 screening (+ likely S-12-039/040/041/042/043, corroborated by ClinCards). **Exception:**
chart review (INV-302) billed 64 subjects but amendment caps it at $3,000 (email 2025-12-15) → cap breach.

**ASCEND:** `total_billed = 21,093.40` = Σ 12 authorized autopay scheduled (7,310.30) + 2 site fees
(10,842.50 + 2,940.60). **Unpaid autopays:** AP-009 S-33-003 V3 **$523.10**, AP-011 S-33-004 V1
**$418.75** (email 2026-04-28). **Exception:** AP-006 S-33-003 Screening scheduled $685.40 but bank
shows **$627.55** (short $57.85) → wrong-amount, NOT unpaid. **Unbilled:** unscheduled repeat-hematology
draws (A-2U1/A-2U2) bill per-procedure, not in autopay register (slack 2026-04-29).

**NORTHSTAR:** `total_collected = 8,806.30` = Ramp deposits 6,284.50 + 2,521.80. **Unbilled:**
S-03-002 Visit 2 (2026-04-15), in Clinical Conductor, not yet invoiced (email 2026-04-22). Watch a
Meridian invoice that must NOT be scoped here.

## 6. Repo structure / deliverables

```
service/
  __init__.py
  schema.sql          # SQLite DDL (the data model)
  ingest.py           # load extraction/ + CSVs/comms into SQLite
  classify.py         # scope each entity to study/site/investigator
  reconcile.py        # the six chains + derived products  ← the graded core
  serve.py            # stdlib HTTP API + GET /reconcile
  emit.py             # write out/<study>/{chains,dashboard,unbilled,unpaid}.json
  cli.py              # `python -m service.cli --reconcile`
  extract/            # extractor (vision/LLM) — writes the cache; offline
extraction/           # committed normalized JSON cache (one file per source doc)
out/                  # produced answer files
tests/                # unit tests on matching logic + public-sample assertions
Makefile              # reconcile / run / selfcheck / up
README.md             # how to run, data model, hard cases, next steps, time spent
```

`make reconcile` → builds db from `extraction/`, runs engine, writes `out/`.
`make run` → serves the API on :8080. `make selfcheck` → runs `conformance/run_conformance.py`.

## 7. Build phases

1. **Extract** every PDF (vision) + parse CSVs/emails/slack → `extraction/*.json` cache.
2. **Schema + ingest** → SQLite loaded from the cache.
3. **Classify** entities to study·site·investigator (+ mislabel/wrong-tenant overrides).
4. **Reconcile engine** → six chains + exceptions.
5. **Derived products** → dashboard, unbilled, unpaid (with discipline rules).
6. **Emit + service** → out/ files + HTTP API + Makefile wiring.
7. **Self-check** → run conformance; iterate until public sample passes; add unit tests.
8. **README** → data-model diagram, hard-case writeup, run instructions.

## 8. Self-review of this plan — issues found and refinements

- **Reproducibility risk:** if extraction needed a live LLM at grade time, `make reconcile` could
  fail without an API key. → **Resolved** by committing the extraction cache; service is offline/stdlib.
- **`total_billed` definition is ambiguous** (face amounts vs collected). The ASCEND sample proves it
  includes authorized autopay scheduled amounts even when unpaid → use Σ billed-intent, not Σ collected.
- **Holdback vs shortfall** is the #1 trap. Engine must compare `paid` to `face×(1−holdback)` within
  tolerance before ever marking `partial`. Encode holdback_pct from the CTA, fall back to inferring it
  from remittance "hold" adjustments.
- **Reused invoice numbers** (INV-001 in two studies; INV-100 ×3) → never key on printed number; use
  `study:type:n` surrogates and store printed number as an attribute. Verified present in the pile.
- **Mislabeled study code (#9)** can't be resolved by printed code or site/PI alone → resolve by the
  pay-chain (remittance→payment→bank) + billed activities; make classification a confidence vote.
- **Unbilled vs unpaid vs exception discipline** — three different buckets that are easy to conflate;
  over-reporting is penalized. Wrong-amount autopay→exception; sent-no-cash→unpaid; holdback→neither.
- **ClinCard typo** `S-19-039` must be normalized to `S-12-039` or its corroboration is lost.
- **Scope creep risk:** focus first on passing all public-sample checks (concrete, known answers),
  then generalize; the hidden set reuses the same patterns.
- **avg_days_to_payment** needs invoice_date and the bank/remittance payment_date paired per settled
  invoice — ensure both dates survive extraction.
```
