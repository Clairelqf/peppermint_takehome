-- Reconciliation store (SQLite). Designed so every entity and every match-chain is a queryable
-- relation. Raw entities are loaded by ingest.py; chain_* / product tables are populated by
-- reconcile.py. The HTTP API (serve.py) reads these tables directly.
--
-- Conventions: money = REAL (dollars), dates = TEXT ISO 'YYYY-MM-DD', ids = stable surrogate keys.

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------- tenants & contract
CREATE TABLE study (
  study_id       TEXT PRIMARY KEY,   -- e.g. 'MRD-204-017' (the study code)
  slug           TEXT NOT NULL,      -- 'study-01-horizon'
  protocol       TEXT,               -- 'HORIZON'
  sponsor        TEXT,
  cro            TEXT,
  site_id        TEXT,               -- 'ARP-12'
  investigator   TEXT,
  holdback_pct   REAL DEFAULT 0,
  overhead_pct   REAL DEFAULT 0,
  payment_terms  TEXT,
  autopay        INTEGER DEFAULT 0   -- 1 if scheduled visits are auto-paid (no site invoice)
);

CREATE TABLE cta_line (
  id            TEXT PRIMARY KEY,     -- '<study>:CTA:<label>'
  study_id      TEXT REFERENCES study(study_id),
  visit_label   TEXT,                 -- 'Screening+TVU', 'V2', 'Visit 2', site-fee name
  kind          TEXT,                 -- 'visit' | 'site_fee' | 'procedure'
  contracted    REAL,
  billed        REAL,                 -- contracted + overhead (what an invoice should total)
  cadence       TEXT,
  cap_amount    REAL                  -- NULL unless the line is capped
);

-- Provenance: one row per ingested source document (PDF-derived JSON, CSV, or comm).
CREATE TABLE document (
  doc_id        TEXT PRIMARY KEY,
  source_file   TEXT,
  doc_type      TEXT,                 -- cta|invoice|remittance|clincard|ctms|autopay_register|bank|register|comm
  study_id      TEXT,                 -- resolved by classify.py (NULL = noise / out of scope)
  scope_confidence TEXT,              -- HIGH|MEDIUM|LOW
  scope_reason  TEXT
);

-- ---------------------------------------------------------------- work performed
CREATE TABLE activity (
  activity_id   TEXT PRIMARY KEY,
  study_id      TEXT,
  subject_id    TEXT,
  visit_label   TEXT,                 -- normalized CTMS visit/procedure name
  raw_visit     TEXT,                 -- as printed in the CTMS export
  procedure     TEXT,
  service_date  TEXT,
  source        TEXT,                 -- RealTime|CRIO|ClinicalConductor
  status        TEXT,
  is_unscheduled INTEGER DEFAULT 0
);

-- ---------------------------------------------------------------- billing
CREATE TABLE invoice (
  invoice_id    TEXT PRIMARY KEY,     -- surrogate (filename-based; printed number is NOT unique)
  study_id      TEXT,
  printed_number TEXT,                -- as printed (reused across studies)
  invoice_date  TEXT,
  service_date  TEXT,
  subject_id    TEXT,
  payor         TEXT,
  bill_to       TEXT,
  kind          TEXT,                 -- visit|site_fee|other
  face_amount   REAL,
  terms         TEXT,
  study_code_printed TEXT,            -- may be WRONG (hard case #9)
  doc_id        TEXT
);
CREATE TABLE invoice_line (
  invoice_id    TEXT REFERENCES invoice(invoice_id),
  description   TEXT,
  amount        REAL
);

CREATE TABLE remittance (
  remittance_id TEXT PRIMARY KEY,
  study_id      TEXT,
  portal        TEXT,
  reference     TEXT,                 -- the PAYMENT reference cited (e.g. 'LR-001')
  payment_date  TEXT,
  payor         TEXT,
  method        TEXT,
  net_paid      REAL,
  doc_id        TEXT
);
CREATE TABLE remittance_line (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  remittance_id TEXT REFERENCES remittance(remittance_id),
  invoice_number TEXT,
  subject_id    TEXT,
  gross         REAL,
  adjustment    REAL,
  adjustment_note TEXT,
  paid          REAL
);

-- ---------------------------------------------------------------- money received
CREATE TABLE bank_txn (
  txn_id        TEXT PRIMARY KEY,     -- Plaid transaction_id
  txn_date      TEXT,
  name          TEXT,
  amount        REAL,
  category      TEXT,
  account_id    TEXT,
  study_id      TEXT,                 -- resolved when matched to a billed item (else NULL)
  matched       INTEGER DEFAULT 0
);

-- A payment = a cash event we reconcile (canonically the bank deposit).
CREATE TABLE payment (
  payment_id    TEXT PRIMARY KEY,     -- = bank txn_id
  study_id      TEXT,
  bank_txn_id   TEXT,
  portal_ref    TEXT,                 -- LR-xxx / RAMP-xxx register reference if known
  method        TEXT,
  amount        REAL,
  pay_date      TEXT,
  payor_name    TEXT
);

-- Portal payment / autopay registers (Ledger Run, Ramp) — corroborating records.
CREATE TABLE portal_register (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  portal        TEXT,
  reference     TEXT,
  posted_date   TEXT,
  payor         TEXT,
  method        TEXT,
  amount        REAL,
  study_id      TEXT
);

CREATE TABLE autopay (
  autopay_id    TEXT PRIMARY KEY,
  study_id      TEXT,
  subject_id    TEXT,
  visit_label   TEXT,
  service_date  TEXT,
  scheduled_amount REAL,
  status        TEXT,                 -- as printed (Authorized)
  deposit_txn_id TEXT,               -- matched bank deposit, if any
  deposited_amount REAL,
  state         TEXT                  -- paid|unpaid|wrong_amount
);

CREATE TABLE clincard (
  clincard_id   TEXT PRIMARY KEY,
  study_id      TEXT,
  subject_printed TEXT,
  subject_id    TEXT,                 -- typo-normalized
  service_date  TEXT,
  visit         TEXT,
  amount        REAL
);

CREATE TABLE comm (
  comm_id       TEXT PRIMARY KEY,
  study_id      TEXT,
  kind          TEXT,                 -- email|slack
  dt            TEXT,
  frm           TEXT,
  to_addr       TEXT,
  subject       TEXT,
  body          TEXT
);

-- ---------------------------------------------------------------- the six match-chains
CREATE TABLE chain_payment_remittance (
  study_id TEXT, payment_id TEXT, remittance_id TEXT, notes TEXT
);
CREATE TABLE chain_invoice_payment (
  study_id TEXT, invoice_id TEXT, payment_id TEXT,
  invoice_amount REAL, amount_settled REAL, status TEXT, notes TEXT
);
CREATE TABLE chain_invoice_activity (
  study_id TEXT, invoice_id TEXT, activity_id TEXT
);
CREATE TABLE chain_remittance_activity (
  study_id TEXT, remittance_id TEXT, activity_id TEXT, invoice_id TEXT, amount_allocated REAL
);
CREATE TABLE chain_activity_cta (
  study_id TEXT, activity_id TEXT, cta_line_id TEXT,
  cta_visit_label TEXT, cta_amount REAL, match_confidence TEXT, notes TEXT
);
CREATE TABLE entity_scope (
  study_id TEXT, entity_type TEXT, entity_id TEXT, site_id TEXT, investigator TEXT
);

-- ---------------------------------------------------------------- derived products
CREATE TABLE exception (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  study_id TEXT, kind TEXT, ref_type TEXT, ref_id TEXT, detail TEXT, amount REAL
);
CREATE TABLE unbilled (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  study_id TEXT, subject_id TEXT, proposed_visit_label TEXT,
  estimated_amount REAL, cta_basis TEXT, evidence TEXT, confidence TEXT
);
CREATE TABLE unpaid (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  study_id TEXT, ref_type TEXT, ref_id TEXT, amount_expected REAL,
  age_days INTEGER, reason TEXT, evidence TEXT, confidence TEXT
);
CREATE TABLE dashboard (
  study_id TEXT PRIMARY KEY,
  site_id TEXT, investigator TEXT,
  total_billed REAL, total_collected REAL, outstanding_ar REAL,
  holdback_withheld REAL, unbilled_estimate REAL,
  exceptions_count INTEGER, avg_days_to_payment REAL
);
