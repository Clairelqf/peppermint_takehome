# Extraction Schema (read this, then extract your assigned PDFs)

You are extracting clinical-trial billing documents into normalized JSON. **Accuracy of every
dollar amount, date, and id is critical** — transcribe verbatim. One JSON file per source PDF.

## Rules

1. For each assigned PDF `documents/<name>.pdf`, **Read it** (it renders as an image — read carefully,
   some are scanned) and write `extraction/<name>.json` (same base name, `.json`).
2. **Money = JSON number**, no `$`, no commas, 2 decimals (`2153.13`). **Dates = `YYYY-MM-DD`.**
3. Transcribe **exactly what is printed**. Do NOT infer the study from the filename — record only
   what the document itself shows. If a field is absent, use `null` (not `""`).
4. Always include a `raw_text` field: a faithful, complete transcription of all visible text
   (including every table row) so nothing is lost. Preserve table structure as best you can.
5. If a number is ambiguous/blurry, transcribe your best read and add a `"notes"` flag.

## Common envelope (every file)

```json
{ "doc_id": "<filename without .pdf>", "source_file": "<filename.pdf>",
  "doc_type": "cta|invoice|remittance|clincard", "raw_text": "<verbatim>", ... }
```

## doc_type = "invoice"

```json
{ "doc_type": "invoice",
  "invoice_number": "INV-002",            // exactly as printed (the printed number is NOT unique)
  "invoice_date": "2022-05-16",
  "service_date": "2022-05-11",           // or null
  "from": "Atlas Research Partners (ARP-12)",
  "bill_to": "Cordis Clinical",           // who it's billed to
  "sponsor_or_payor_printed": "Meridian Therapeutics, Inc.",  // the "→ X" target / sponsor, or null
  "study_code_printed": "MRD-204-017",    // or null
  "protocol_printed": "HORIZON",          // or null
  "site_printed": "ARP-12",               // or null
  "subject_id": "S-12-002",               // or null (site-fee invoices have none)
  "kind": "visit|site_fee|other",         // visit = billed for a subject visit; site_fee = startup/admin/pharmacy/advertising/etc
  "lines": [ {"description": "Screening Visit — procedures", "amount": 1722.50},
             {"description": "Overhead @ 25%", "amount": 430.63} ],
  "total": 2153.13,
  "terms": "Net 30",                      // or null
  "notes": null }
```

## doc_type = "remittance"

```json
{ "doc_type": "remittance",
  "portal": "Ledger Run|Cordis|Vantix|Ramp",
  "reference": "LR-001",                  // the PAYMENT reference this advice cites (may differ from filename)
  "payment_date": "2022-09-29",
  "payor": "Meridian Therapeutics",
  "method": "ACH|CHECK|WIRE|CARD",        // or null
  "net_paid": 7354.69,
  "lines": [ {"invoice": "INV-001", "subject": "S-12-001",
              "gross": 2983.75, "adjustment": -298.37, "adjustment_note": "hold", "paid": 2685.38} ],
  "total": 7354.69,
  "notes": null }
```

## doc_type = "clincard"

```json
{ "doc_type": "clincard",
  "subject_id_printed": "S-19-039",       // exactly as printed (may contain a typo)
  "service_date": "2023-02-01",
  "visit": "Screening",                   // or null
  "amount": 75.00,                        // the reimbursement amount
  "card_or_ref": null,
  "notes": null }
```

## doc_type = "cta"  (most important — the price/rule source of truth; be exhaustive)

```json
{ "doc_type": "cta",
  "study_code": "MRD-204-017",
  "protocol": "HORIZON",
  "sponsor": "Meridian Therapeutics",
  "cro": "Cordis Clinical",               // or null
  "site": "ARP-12",                       // or null
  "investigator": "Elena Park",           // or null
  "rules": {
    "holdback_pct": 10,                   // % withheld per payment, or null
    "overhead_pct": 25,                   // markup on procedure cost, or null
    "payment_terms": "Net 30",            // or null
    "screen_failure": "<verbatim rule + any cap>",   // or null
    "unscheduled": "<verbatim provision: is per-procedure billing of unscheduled visits allowed?>",  // or null
    "caps": [ {"item": "chart review", "cap_amount": 3000, "note": "<verbatim>"} ]   // [] if none
  },
  // Per-visit total prices (column totals of the grid), if shown:
  "visit_budget": [ {"visit_label": "Screening", "amount": 2153.13} ],
  // Procedure-level grid cells, if the CTA lists them (procedure x visit -> amount):
  "procedure_grid": [ {"visit": "Screening", "procedure": "Ultrasound", "amount": 850.00} ],
  // Non-visit site fees:
  "site_fees": [ {"name": "Site start-up", "amount": 5000.00},
                 {"name": "Annual admin / IRB", "amount": 3000.00},
                 {"name": "Pharmacy maintenance (per year)", "amount": 0.00},
                 {"name": "Advertising / recruitment", "amount": 0.00} ],
  "raw_text": "<COMPLETE verbatim transcription of the whole CTA incl. every budget table row and rule>" }
```

Capture **everything** in the CTA's budget table and rules section — per-visit prices, per-procedure
prices, all site fees with amounts, holdback %, overhead %, payment terms, screen-failure terms,
unscheduled-visit provisions, and any caps. This is the reconciliation source of truth.
