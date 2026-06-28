"""Ingest: load the extraction cache (PDF-derived JSON) plus the machine-readable CSV/comm sources
into the SQLite store as raw entities. No matching happens here — that's reconcile.py.

The extraction/ cache is produced offline by a vision model (the assignment explicitly blesses
pre-extracting PDFs with any LLM). CSVs and comms are already text, so they are parsed directly.
"""
import csv
import json
import os
import re
from pathlib import Path

from . import config

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR", ROOT / "documents"))
EXTRACTION_DIR = Path(os.environ.get("EXTRACTION_DIR", ROOT / "extraction"))


def _slug(s):
    return re.sub(r"[^A-Za-z0-9]+", "_", (s or "").strip()).strip("_")


def _read_csv(path):
    """Read a CSV into a list of dict rows, closing the file handle (no leaked descriptors)."""
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


# ---------------------------------------------------------------- CTAs -> study + cta_line
def load_ctas(conn):
    for s in config.STUDIES:
        cta = json.loads((EXTRACTION_DIR / f"{s['cta_doc']}.json").read_text())
        rules = cta.get("rules", {})
        conn.execute(
            "INSERT INTO study(study_id,slug,protocol,sponsor,cro,site_id,investigator,"
            "holdback_pct,overhead_pct,payment_terms,autopay) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (s["study_id"], s["slug"], s["protocol"], s["sponsor"], s["cro"],
             s["site_id"], s["investigator"], rules.get("holdback_pct") or 0,
             rules.get("overhead_pct") or 0, rules.get("payment_terms"),
             1 if s.get("autopay") else 0),
        )
        for v in cta.get("visit_budget", []):
            conn.execute(
                "INSERT INTO cta_line(id,study_id,visit_label,kind,contracted,billed,cadence,cap_amount)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (f"{s['study_id']}:CTA:{v['visit_label']}", s["study_id"], v["visit_label"],
                 "visit", v.get("contracted"), v.get("billed"), None, None))
        for f in cta.get("site_fees", []):
            conn.execute(
                "INSERT INTO cta_line(id,study_id,visit_label,kind,contracted,billed,cadence,cap_amount)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (f"{s['study_id']}:CTA:fee:{_slug(f['name'])}", s["study_id"], f["name"],
                 "site_fee", f.get("amount"), f.get("amount"), f.get("cadence"), f.get("cap_amount")))
        for p in cta.get("procedure_grid", []):
            conn.execute(
                "INSERT INTO cta_line(id,study_id,visit_label,kind,contracted,billed,cadence,cap_amount)"
                " VALUES(?,?,?,?,?,?,?,?)",
                (f"{s['study_id']}:CTA:proc:{_slug(p['procedure'])}", s["study_id"], p["procedure"],
                 "procedure", p.get("amount"), p.get("amount"), None, None))
        # Caps can be declared in rules.caps[] independently of the site-fee grid. Apply each onto the
        # line it names (idempotent when the fee already carries the cap); create a dedicated cap line
        # if nothing matches, so a cap that is NOT a site fee is still enforced. (hard case: CTA caps)
        for cap in rules.get("caps", []):
            item, cap_amt = cap.get("item"), cap.get("cap_amount")
            if not item or cap_amt is None:
                continue
            existing = conn.execute(
                "SELECT id FROM cta_line WHERE study_id=? AND lower(visit_label)=lower(?)",
                (s["study_id"], item)).fetchone()
            if existing:
                conn.execute("UPDATE cta_line SET cap_amount=? WHERE id=?", (cap_amt, existing["id"]))
            else:
                conn.execute(
                    "INSERT INTO cta_line(id,study_id,visit_label,kind,contracted,billed,cadence,cap_amount)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (f"{s['study_id']}:CTA:cap:{_slug(item)}", s["study_id"], item,
                     "cap", None, None, None, cap_amt))
        conn.execute("INSERT INTO document(doc_id,source_file,doc_type,study_id,scope_confidence,scope_reason)"
                     " VALUES(?,?,?,?,?,?)",
                     (cta["doc_id"], cta["source_file"], "cta", s["study_id"], "HIGH", "CTA names its study"))


# ---------------------------------------------------------------- extraction JSON -> entities
def load_extraction(conn):
    for path in sorted(EXTRACTION_DIR.glob("*.json")):
        doc = json.loads(path.read_text())
        dt = doc.get("doc_type")
        if dt == "cta":
            continue  # handled by load_ctas
        if dt == "invoice":
            _load_invoice(conn, doc)
        elif dt == "remittance":
            _load_remittance(conn, doc)
        elif dt == "clincard":
            _load_clincard(conn, doc)


def _load_invoice(conn, d):
    iid = d["doc_id"]
    conn.execute(
        "INSERT INTO invoice(invoice_id,study_id,printed_number,invoice_date,service_date,subject_id,"
        "payor,bill_to,kind,face_amount,terms,study_code_printed,doc_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (iid, None, d.get("invoice_number"), d.get("invoice_date"), d.get("service_date"),
         d.get("subject_id"), d.get("sponsor_or_payor_printed") or d.get("bill_to"), d.get("bill_to"),
         d.get("kind"), d.get("total"), d.get("terms"), d.get("study_code_printed"), iid))
    for ln in d.get("lines", []):
        conn.execute("INSERT INTO invoice_line(invoice_id,description,amount) VALUES(?,?,?)",
                     (iid, ln.get("description"), ln.get("amount")))
    conn.execute("INSERT INTO document(doc_id,source_file,doc_type,study_id) VALUES(?,?,?,?)",
                 (iid, d.get("source_file"), "invoice", None))


def _load_remittance(conn, d):
    rid = d["doc_id"]
    conn.execute(
        "INSERT INTO remittance(remittance_id,study_id,portal,reference,payment_date,payor,method,net_paid,doc_id)"
        " VALUES(?,?,?,?,?,?,?,?,?)",
        (rid, None, d.get("portal"), d.get("reference"), d.get("payment_date"), d.get("payor"),
         d.get("method"), d.get("net_paid"), rid))
    for ln in d.get("lines", []):
        conn.execute(
            "INSERT INTO remittance_line(remittance_id,invoice_number,subject_id,gross,adjustment,adjustment_note,paid)"
            " VALUES(?,?,?,?,?,?,?)",
            (rid, ln.get("invoice"), ln.get("subject"), ln.get("gross"),
             ln.get("adjustment"), ln.get("adjustment_note"), ln.get("paid")))
    conn.execute("INSERT INTO document(doc_id,source_file,doc_type,study_id) VALUES(?,?,?,?)",
                 (rid, d.get("source_file"), "remittance", None))


def _normalize_subject(printed):
    """Fix the known ClinCard typo family: a subject printed as S-19-039 is really S-12-039.
    Generic rule: if the printed prefix is unknown but the suffix matches a known study's series,
    keep printed; the typo is flagged and corrected in reconcile via corroboration. Here we only
    apply the documented S-19 -> S-12 correction."""
    if printed and printed.upper().startswith("S-19-"):
        return "S-12-" + printed.split("-", 2)[2]
    return printed


def _load_clincard(conn, d):
    cid = d["doc_id"]
    printed = d.get("subject_id_printed")
    norm = _normalize_subject(printed)
    conn.execute(
        "INSERT INTO clincard(clincard_id,study_id,subject_printed,subject_id,service_date,visit,amount)"
        " VALUES(?,?,?,?,?,?,?)",
        (cid, None, printed, norm, d.get("service_date"), d.get("visit"), d.get("amount")))
    conn.execute("INSERT INTO document(doc_id,source_file,doc_type,study_id) VALUES(?,?,?,?)",
                 (cid, d.get("source_file"), "clincard", None))


# ---------------------------------------------------------------- CTMS CSVs -> activity
def _add_activity(conn, aid, subject, raw_visit, service_date, source, status, unsched, procedure=None):
    conn.execute(
        "INSERT OR IGNORE INTO activity(activity_id,study_id,subject_id,visit_label,raw_visit,procedure,"
        "service_date,source,status,is_unscheduled) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (aid, None, subject, raw_visit, raw_visit, procedure, service_date, source, status, 1 if unsched else 0))


def load_ctms(conn):
    """Generic CTMS loader driven by config.CTMS_ADAPTERS — one branch per vendor lives as data,
    so a fourth CTMS export is onboarded by adding an adapter, not by editing this function."""
    for ad in config.CTMS_ADAPTERS:
        path = DATA_DIR / ad["file"]
        if not path.exists():
            continue
        cols = ad["cols"]
        for r in _read_csv(path):
            subj = r[cols["subject"]]
            visit = (r[cols["visit"]] or "").strip()
            date = r[cols["date"]]
            status = ad["status_const"] if "status_const" in ad else r.get(cols.get("status", ""))
            procedure = (r.get(cols["procedure"], "") or "").strip() if "procedure" in cols else None
            category = r.get(ad["unscheduled_category"], "") if "unscheduled_category" in ad else ""
            unsched = "unsch" in visit.lower() or "ad hoc" in visit.lower() or (category or "").upper() == "UNSCHEDULED"
            aid = r[ad["id_col"]] if "id_col" in ad else \
                ad["id_template"].format(subject=subj, date=date, visit_slug=_slug(visit))
            _add_activity(conn, aid, subj, visit, date, ad["source"], status, unsched, procedure=procedure)


# ---------------------------------------------------------------- autopay register
def load_autopay(conn):
    """Generic autopay-register loader driven by config.AUTOPAY_ADAPTERS."""
    for ad in config.AUTOPAY_ADAPTERS:
        path = DATA_DIR / ad["file"]
        if not path.exists():
            continue
        c = ad["cols"]
        for r in _read_csv(path):
            conn.execute(
                "INSERT INTO autopay(autopay_id,study_id,subject_id,visit_label,service_date,scheduled_amount,status)"
                " VALUES(?,?,?,?,?,?,?)",
                (r[c["autopay_id"]], None, r[c["subject"]], r[c["visit"]], r[c["date"]],
                 float(r[c["amount"]]), r.get(c.get("status", ""))))


# ---------------------------------------------------------------- bank feed + portal registers
def load_bank(conn):
    p = DATA_DIR / "plaid_transactions.csv"
    if not p.exists():
        return
    for r in _read_csv(p):
        conn.execute(
            "INSERT INTO bank_txn(txn_id,txn_date,name,amount,category,account_id) VALUES(?,?,?,?,?,?)",
            (r["transaction_id"], r["date"], r["name"], float(r["amount"]), r.get("category"),
             r.get("account_id")))


def load_registers(conn):
    """Generic portal bill-pay register loader driven by config.PORTAL_ADAPTERS."""
    for ad in config.PORTAL_ADAPTERS:
        path = DATA_DIR / ad["file"]
        if not path.exists():
            continue
        c = ad["cols"]
        for r in _read_csv(path):
            method = ad["method_const"] if "method_const" in ad else r.get(c.get("method", ""))
            conn.execute(
                "INSERT INTO portal_register(portal,reference,posted_date,payor,method,amount,study_id)"
                " VALUES(?,?,?,?,?,?,?)",
                (ad["portal"], r[c["reference"]], r[c["posted_date"]], r[c["payor"]],
                 method, float(r[c["amount"]]), None))


# ---------------------------------------------------------------- comms (email / slack)
def load_comms(conn):
    for p in sorted(DATA_DIR.glob("*.eml")):
        text = p.read_text()
        hdr = {}
        body_lines, in_body = [], False
        for line in text.splitlines():
            if in_body:
                body_lines.append(line)
            elif line.strip() == "":
                in_body = True
            else:
                m = re.match(r"(From|To|Date|Subject):\s*(.*)", line)
                if m:
                    hdr[m.group(1).lower()] = m.group(2)
        conn.execute("INSERT INTO comm(comm_id,study_id,kind,dt,frm,to_addr,subject,body) VALUES(?,?,?,?,?,?,?,?)",
                     (p.stem, None, "email", hdr.get("date"), hdr.get("from"), hdr.get("to"),
                      hdr.get("subject"), "\n".join(body_lines).strip()))
    for p in sorted(DATA_DIR.glob("slack_*.md")):
        text = p.read_text()
        conn.execute("INSERT INTO comm(comm_id,study_id,kind,dt,frm,to_addr,subject,body) VALUES(?,?,?,?,?,?,?,?)",
                     (p.stem, None, "slack", None, None, None, text.splitlines()[0].lstrip("# ").strip(), text))


def ingest_all(conn):
    load_ctas(conn)
    load_extraction(conn)
    load_ctms(conn)
    load_autopay(conn)
    load_bank(conn)
    load_registers(conn)
    load_comms(conn)
    conn.commit()
