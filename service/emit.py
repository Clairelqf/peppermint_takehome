"""Build the four canonical answer objects per study from the chain_* / product tables, and write
them to out/<slug>/. The same builders back the HTTP API, so the files and the live service agree."""
import json
from collections import defaultdict
from pathlib import Path

from . import config


def _rows(conn, sql, *args):
    return conn.execute(sql, args).fetchall()


def chains(conn, study_id):
    site_pi = conn.execute("SELECT site_id,investigator FROM study WHERE study_id=?", (study_id,)).fetchone()

    # payment -> remittance (include matched payments with no advice, annotated)
    p2r = []
    for p in _rows(conn, "SELECT * FROM payment WHERE study_id=? ORDER BY pay_date", study_id):
        rids = [r["remittance_id"] for r in _rows(
            conn, "SELECT remittance_id FROM chain_payment_remittance WHERE payment_id=?", p["payment_id"])]
        note = None if rids else f"no remittance advice; settled via register/autopay (ref {p['portal_ref'] or 'n/a'})"
        p2r.append({"payment_id": p["payment_id"], "remittance_ids": rids, "notes": note})

    # invoice -> payment (aggregate the split rows back per invoice)
    agg = defaultdict(lambda: {"payment_ids": [], "invoice_amount": None, "amount_settled": 0.0,
                               "status": None, "notes": None})
    for r in _rows(conn, "SELECT * FROM chain_invoice_payment WHERE study_id=? ", study_id):
        a = agg[r["invoice_id"]]
        if r["payment_id"]:
            a["payment_ids"].append(r["payment_id"])
        a["invoice_amount"] = r["invoice_amount"]
        a["amount_settled"] = round(a["amount_settled"] + (r["amount_settled"] or 0), 2)
        if a["status"] is None or r["notes"] != "additional payment":
            a["status"], a["notes"] = r["status"], r["notes"]
    i2p = [{"invoice_id": k, **v} for k, v in agg.items()]

    i2a = [{"invoice_id": r["invoice_id"],
            "activity_ids": [x["activity_id"] for x in _rows(
                conn, "SELECT activity_id FROM chain_invoice_activity WHERE invoice_id=?", r["invoice_id"])]}
           for r in _rows(conn, "SELECT DISTINCT invoice_id FROM chain_invoice_activity WHERE study_id=?", study_id)]

    r2a = []
    for r in _rows(conn, "SELECT DISTINCT remittance_id FROM chain_remittance_activity WHERE study_id=?", study_id):
        lines = [{"activity_id": x["activity_id"], "invoice_id": x["invoice_id"],
                  "amount_allocated": x["amount_allocated"]}
                 for x in _rows(conn, "SELECT * FROM chain_remittance_activity WHERE remittance_id=?", r["remittance_id"])]
        r2a.append({"remittance_id": r["remittance_id"], "lines": lines})

    a2c = [{"activity_id": r["activity_id"], "cta_visit_label": r["cta_visit_label"],
            "cta_amount": r["cta_amount"], "match_confidence": r["match_confidence"], "notes": r["notes"]}
           for r in _rows(conn, "SELECT * FROM chain_activity_cta WHERE study_id=?", study_id)]

    scope = [{"entity_type": r["entity_type"], "entity_id": r["entity_id"], "study_id": study_id,
              "site_id": r["site_id"], "investigator": r["investigator"]}
             for r in _rows(conn, "SELECT * FROM entity_scope WHERE study_id=?", study_id)]

    return {
        "study_id": study_id, "site_id": site_pi["site_id"], "investigator": site_pi["investigator"],
        "payment_to_remittance": p2r, "invoice_to_payment": i2p, "invoice_to_activities": i2a,
        "remittance_to_activities": r2a, "activity_to_cta": a2c, "entity_scope": scope,
    }


def dashboard(conn, study_id):
    r = conn.execute("SELECT * FROM dashboard WHERE study_id=?", (study_id,)).fetchone()
    return {k: r[k] for k in r.keys()}


def unbilled(conn, study_id):
    return [{"subject_id": r["subject_id"], "proposed_visit_label": r["proposed_visit_label"],
             "estimated_amount": r["estimated_amount"], "cta_basis": r["cta_basis"],
             "evidence": r["evidence"], "confidence": r["confidence"]}
            for r in _rows(conn, "SELECT * FROM unbilled WHERE study_id=? ORDER BY subject_id", study_id)]


def unpaid(conn, study_id):
    return [{"ref_type": r["ref_type"], "ref_id": r["ref_id"], "amount_expected": r["amount_expected"],
             "age_days": r["age_days"], "reason": r["reason"], "evidence": r["evidence"],
             "confidence": r["confidence"]}
            for r in _rows(conn, "SELECT * FROM unpaid WHERE study_id=? ORDER BY ref_id", study_id)]


def emit_all(conn, out_dir):
    out = Path(out_dir)
    for s in config.STUDIES:
        d = out / s["slug"]
        d.mkdir(parents=True, exist_ok=True)
        (d / "chains.json").write_text(json.dumps(chains(conn, s["study_id"]), indent=2))
        (d / "dashboard.json").write_text(json.dumps(dashboard(conn, s["study_id"]), indent=2))
        (d / "unbilled.json").write_text(json.dumps(unbilled(conn, s["study_id"]), indent=2))
        (d / "unpaid.json").write_text(json.dumps(unpaid(conn, s["study_id"]), indent=2))
    return [s["slug"] for s in config.STUDIES]
