"""Classification: scope every entity to study - site - investigator by its *contents*.

A weighted vote over independent signals (subject-id prefix, payor/CRO/portal name, printed study
code). Subject and payor are strong; the printed study code is weak and can be outvoted — that's how
a mislabeled invoice (INV-021, printed ASCEND but a Meridian/S-12 doc) is scoped to HORIZON, and how
a doc that references the wrong tenant is corrected (hard cases #8, #9). Filenames are never used.
"""
from . import config

W_SUBJECT = 3
W_PAYOR = 3
W_PORTAL = 2
W_CODE = 1


def vote(signals):
    """signals: list of (study_id|None, weight, reason). Returns (study_id, confidence, reason)."""
    tally, reasons = {}, {}
    for sid, w, why in signals:
        if not sid:
            continue
        tally[sid] = tally.get(sid, 0) + w
        reasons.setdefault(sid, []).append(why)
    if not tally:
        return None, "LOW", "no content signal"
    ranked = sorted(tally.items(), key=lambda kv: -kv[1])
    top, top_w = ranked[0]
    margin = top_w - (ranked[1][1] if len(ranked) > 1 else 0)
    conf = "HIGH" if top_w >= W_SUBJECT and margin >= W_SUBJECT else ("MEDIUM" if top_w >= W_PORTAL else "LOW")
    why = "; ".join(reasons[top])
    if len(ranked) > 1:
        why += f" (outvoted {ranked[1][0]})"
    return top, conf, why


def _set(conn, table, key_col, key, study_id):
    conn.execute(f"UPDATE {table} SET study_id=? WHERE {key_col}=?", (study_id, key))


def classify_all(conn):
    # --- subject-keyed entities: activities, autopays, clincards -----------------------------
    for aid, subj in conn.execute("SELECT activity_id,subject_id FROM activity").fetchall():
        _set(conn, "activity", "activity_id", aid, config.study_by_subject(subj))
    for aid, subj in conn.execute("SELECT autopay_id,subject_id FROM autopay").fetchall():
        _set(conn, "autopay", "autopay_id", aid, config.study_by_subject(subj))
    for cid, subj in conn.execute("SELECT clincard_id,subject_id FROM clincard").fetchall():
        _set(conn, "clincard", "clincard_id", cid, config.study_by_subject(subj))

    # --- invoices: subject + payor outvote the printed study code ----------------------------
    for row in conn.execute("SELECT invoice_id,subject_id,payor,bill_to,study_code_printed FROM invoice").fetchall():
        sigs = [
            (config.study_by_subject(row["subject_id"]), W_SUBJECT, f"subject {row['subject_id']}"),
            (config.study_by_payor(row["payor"]), W_PAYOR, f"payor {row['payor']}"),
            (config.study_by_payor(row["bill_to"]), W_PORTAL, f"bill-to {row['bill_to']}"),
            (config.study_by_code(row["study_code_printed"]), W_CODE, f"printed code {row['study_code_printed']}"),
        ]
        sid, conf, why = vote(sigs)
        conn.execute("UPDATE invoice SET study_id=? WHERE invoice_id=?", (sid, row["invoice_id"]))
        conn.execute("UPDATE document SET study_id=?,scope_confidence=?,scope_reason=? WHERE doc_id=?",
                     (sid, conf, why, row["invoice_id"]))

    # --- remittances: payor + portal + the studies of the invoices/subjects they pay ----------
    for r in conn.execute("SELECT remittance_id,portal,payor FROM remittance").fetchall():
        sigs = [(config.study_by_payor(r["payor"]), W_PAYOR, f"payor {r['payor']}"),
                (config.study_by_payor(r["portal"]), W_PORTAL, f"portal {r['portal']}")]
        for ln in conn.execute("SELECT subject_id FROM remittance_line WHERE remittance_id=?",
                               (r["remittance_id"],)).fetchall():
            sigs.append((config.study_by_subject(ln["subject_id"]), W_SUBJECT, f"line subject {ln['subject_id']}"))
        sid, conf, why = vote(sigs)
        conn.execute("UPDATE remittance SET study_id=? WHERE remittance_id=?", (sid, r["remittance_id"]))
        conn.execute("UPDATE document SET study_id=?,scope_confidence=?,scope_reason=? WHERE doc_id=?",
                     (sid, conf, why, r["remittance_id"]))

    # --- portal registers + bank txns: by payor name (bank finalized when matched in reconcile)
    for rid, payor in conn.execute("SELECT id,payor FROM portal_register").fetchall():
        conn.execute("UPDATE portal_register SET study_id=? WHERE id=?", (config.study_by_payor(payor), rid))
    for t in conn.execute("SELECT txn_id,name,amount FROM bank_txn").fetchall():
        if t["amount"] > 0:  # deposits only; tentative payor-based scope
            _set(conn, "bank_txn", "txn_id", t["txn_id"], config.study_by_payor(t["name"]))

    # --- comms: scan the body for a study code, protocol, or subject id -----------------------
    for c in conn.execute("SELECT comm_id,subject,body FROM comm").fetchall():
        text = f"{c['subject']}\n{c['body']}"
        sid = None
        for s in config.STUDIES:
            if s["study_id"] in text or s["protocol"] in text or s["subject_prefix"] in text \
               or any(a in text.lower() for a in s["payor_aliases"]):
                sid = s["study_id"]
                break
        conn.execute("UPDATE comm SET study_id=? WHERE comm_id=?", (sid, c["comm_id"]))

    conn.commit()
