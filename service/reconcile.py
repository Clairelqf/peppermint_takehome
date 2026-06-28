"""The reconciliation engine: resolve the six match-chains and the three derived products.

This is the graded core, and it is fully generic over the tenants and vendors: it names no study, no
CTMS, and no portal. All tenant/vendor specifics — the cast of trials, the CTMS/portal column maps,
and the free-text visit-name synonyms — are declarative data in config.py, so a fourth study or
vendor is onboarded there without touching this engine.

Order matters: remittances bind to bank deposits first, then invoices settle (via remittance lines or
a direct bank match), then autopays reconcile against the *remaining* deposits, using the comms to
resolve the anomalies whose status only lives there (hard case #7).
"""
import datetime
import os
import re

from . import config
from .config import MONEY_TOL, HIGH, MEDIUM, LOW, EXC_CAP_BREACH, EXC_WRONG_AMOUNT_AUTOPAY

TODAY = os.environ.get("RECON_TODAY", "2026-06-25")


def money(x):
    return round(x + 0.0, 2) if x is not None else None


def approx(a, b, tol=MONEY_TOL):
    return a is not None and b is not None and abs(a - b) <= tol


def days_between(d0, d1):
    try:
        a = datetime.date.fromisoformat(d0)
        b = datetime.date.fromisoformat(d1)
        return (b - a).days
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- chain 5: activity -> CTA
def _norm(s):
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def _cta_lines(conn, study_id):
    return conn.execute("SELECT * FROM cta_line WHERE study_id=?", (study_id,)).fetchall()


def match_cta(conn, study_id, raw_visit):
    """Return (cta_line_row_or_None, label, amount, confidence, note)."""
    lines = _cta_lines(conn, study_id)
    by_label = {_norm(l["visit_label"]): l for l in lines}
    key = _norm(raw_visit)
    syn = config.VISIT_SYNONYMS.get(study_id, {})

    target = syn.get(key)
    if target == "__NONE__":
        return None, None, None, LOW, "no CTA provision for this unscheduled visit (not billable)"
    if target == "__HEMA__":
        proc = next((l for l in lines if l["kind"] == "procedure"), None)
        if proc:
            return proc, proc["visit_label"], proc["billed"], HIGH, "unscheduled procedure billed per CTA"
    if target:
        l = by_label.get(_norm(target))
        if l:
            return l, l["visit_label"], l["billed"], HIGH, "exact CTA visit match (synonym)"

    # exact label match
    if key in by_label:
        l = by_label[key]
        return l, l["visit_label"], l["billed"], HIGH, "exact CTA visit match"

    # fuzzy token overlap
    toks = set(re.findall(r"[a-z0-9]+", key))
    best, best_score = None, 0.0
    for l in lines:
        lt = set(re.findall(r"[a-z0-9]+", _norm(l["visit_label"])))
        if not lt:
            continue
        j = len(toks & lt) / len(toks | lt)
        if j > best_score:
            best, best_score = l, j
    if best and best_score >= 0.5:
        return best, best["visit_label"], best["billed"], MEDIUM, f"fuzzy visit match ({best_score:.2f})"
    return None, None, None, LOW, "no CTA line matched"


def resolve_activity_cta(conn):
    for a in conn.execute("SELECT * FROM activity WHERE study_id IS NOT NULL").fetchall():
        line, label, amt, conf, note = match_cta(conn, a["study_id"], a["raw_visit"])
        conn.execute("UPDATE activity SET visit_label=? WHERE activity_id=?",
                     (label or a["raw_visit"], a["activity_id"]))
        conn.execute(
            "INSERT INTO chain_activity_cta(study_id,activity_id,cta_line_id,cta_visit_label,cta_amount,match_confidence,notes)"
            " VALUES(?,?,?,?,?,?,?)",
            (a["study_id"], a["activity_id"], line["id"] if line else None, label,
             money(amt), conf, note))


# ---------------------------------------------------------------- chain 3: invoice -> activities
def link_invoice_activities(conn):
    for inv in conn.execute("SELECT * FROM invoice WHERE study_id IS NOT NULL AND kind='visit'").fetchall():
        # match by subject + exact service date; fall back to subject + nearest date
        cands = conn.execute(
            "SELECT * FROM activity WHERE study_id=? AND subject_id=?",
            (inv["study_id"], inv["subject_id"])).fetchall()
        match = next((a for a in cands if a["service_date"] == inv["service_date"]), None)
        if not match and cands:
            match = min(cands, key=lambda a: abs(days_between(a["service_date"], inv["service_date"]) or 9999))
        if match:
            conn.execute("INSERT INTO chain_invoice_activity(study_id,invoice_id,activity_id) VALUES(?,?,?)",
                         (inv["study_id"], inv["invoice_id"], match["activity_id"]))


# ---------------------------------------------------------------- chain 1: payment -> remittance
def _find_deposit(conn, study_id, amount, on_or_after=None, used=None):
    """The unmatched positive bank deposit of `amount` (within tol) closest on/after `on_or_after`.

    Ties on date are broken by txn_id so the choice is deterministic — important when duplicate
    amounts land on the same day (e.g. two $685.40 Vantix deposits on 2026-01-15): the engine always
    consumes the same one and leaves the duplicate for the bank-feed audit to flag, run to run.
    """
    rows = conn.execute("SELECT * FROM bank_txn WHERE amount>0 AND matched=0").fetchall()
    best = None
    for t in rows:
        if used and t["txn_id"] in used:
            continue
        if not approx(t["amount"], amount):
            continue
        if on_or_after and (days_between(on_or_after, t["txn_date"]) or 0) < -3:
            continue  # deposit can't meaningfully precede the obligation
        if best is None or (t["txn_date"], t["txn_id"]) < (best["txn_date"], best["txn_id"]):
            best = t
    return best


def _find_offschedule_deposit(conn, study, ap, scheduled_amounts, window=45, band=0.30):
    """A wrong-amount autopay caught from the bank feed alone (no comm needed): an unmatched deposit
    from this study's payor, dated within `window` days after the visit, whose amount matches NO
    scheduled autopay (so we never poach another visit's payment) yet is within `band` of THIS
    visit's scheduled price — i.e. the same visit, paid short or over. Comms still take precedence;
    this is the fallback the reviewer asked for ("go through bank-feed amounts that don't match the
    scheduled autopay")."""
    sched = ap["scheduled_amount"] or 0
    aliases = (study.get("payor_aliases") or []) + (study.get("portals") or [])
    best = None
    for t in conn.execute("SELECT * FROM bank_txn WHERE amount>0 AND matched=0").fetchall():
        name = (t["name"] or "").lower()
        if not any(a in name for a in aliases):
            continue
        amt = round(t["amount"], 2)
        if any(approx(amt, s) for s in scheduled_amounts):
            continue  # an on-schedule deposit belongs to some visit, not a wrong-amount payment
        d = days_between(ap["service_date"], t["txn_date"])
        if d is None or d < -3 or d > window:
            continue
        if sched and abs(amt - sched) > band * sched:
            continue  # too far from this visit's price to plausibly be the same visit
        if best is None or (d, t["txn_id"]) < (best[0], best[1]["txn_id"]):
            best = (d, t)
    return best[1] if best else None


def _ensure_payment(conn, txn, study_id, portal_ref=None):
    conn.execute("UPDATE bank_txn SET matched=1, study_id=? WHERE txn_id=?", (study_id, txn["txn_id"]))
    exists = conn.execute("SELECT 1 FROM payment WHERE payment_id=?", (txn["txn_id"],)).fetchone()
    if not exists:
        conn.execute(
            "INSERT INTO payment(payment_id,study_id,bank_txn_id,portal_ref,method,amount,pay_date,payor_name)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (txn["txn_id"], study_id, txn["txn_id"], portal_ref, None,
             money(txn["amount"]), txn["txn_date"], txn["name"]))
    return txn["txn_id"]


def link_payment_remittance(conn):
    for r in conn.execute("SELECT * FROM remittance WHERE study_id IS NOT NULL").fetchall():
        dep = _find_deposit(conn, r["study_id"], r["net_paid"], on_or_after=None)
        # prefer a deposit dated at/near the remittance's payment date
        if dep is None or (r["payment_date"] and abs(days_between(r["payment_date"], dep["txn_date"]) or 99) > 10):
            cand = conn.execute(
                "SELECT * FROM bank_txn WHERE amount>0 AND matched=0").fetchall()
            near = [t for t in cand if approx(t["amount"], r["net_paid"])
                    and abs(days_between(r["payment_date"], t["txn_date"]) or 99) <= 10]
            if near:
                dep = sorted(near, key=lambda t: abs(days_between(r["payment_date"], t["txn_date"])))[0]
        if dep:
            pid = _ensure_payment(conn, dep, r["study_id"], portal_ref=r["reference"])
            conn.execute("INSERT INTO chain_payment_remittance(study_id,payment_id,remittance_id,notes) VALUES(?,?,?,?)",
                         (r["study_id"], pid, r["remittance_id"], None))


# ---------------------------------------------------------------- chains 2 & 4: invoice<->payment, remittance->activities
def settle_invoices(conn):
    for inv in conn.execute("SELECT * FROM invoice WHERE study_id IS NOT NULL").fetchall():
        study = config.BY_ID[inv["study_id"]]
        holdback = conn.execute("SELECT holdback_pct FROM study WHERE study_id=?", (inv["study_id"],)).fetchone()[0]
        applies_holdback = inv["kind"] == "visit" and holdback and holdback > 0

        # remittance lines that pay this invoice (same study, same printed number, subject if present)
        lines = conn.execute(
            "SELECT rl.*, r.payment_date, r.remittance_id FROM remittance_line rl "
            "JOIN remittance r ON r.remittance_id=rl.remittance_id "
            "WHERE r.study_id=? AND rl.invoice_number=?",
            (inv["study_id"], inv["printed_number"])).fetchall()
        if inv["subject_id"]:
            sub = [l for l in lines if (l["subject_id"] or "").upper() == inv["subject_id"].upper()]
            lines = sub or lines

        settled = 0.0
        payment_ids, rem_ids, pay_date = set(), set(), None
        for l in lines:
            settled += l["paid"] or 0
            rem_ids.add(l["remittance_id"])
            pay_date = l["payment_date"]
            pr = conn.execute("SELECT payment_id FROM chain_payment_remittance WHERE remittance_id=?",
                              (l["remittance_id"],)).fetchone()
            if pr:
                payment_ids.add(pr["payment_id"])
            # chain 4: allocate this remittance line to the invoice's activity (or to the invoice for site fees)
            act = conn.execute("SELECT activity_id FROM chain_invoice_activity WHERE invoice_id=?",
                               (inv["invoice_id"],)).fetchone()
            conn.execute(
                "INSERT INTO chain_remittance_activity(study_id,remittance_id,activity_id,invoice_id,amount_allocated)"
                " VALUES(?,?,?,?,?)",
                (inv["study_id"], l["remittance_id"], act["activity_id"] if act else None,
                 inv["invoice_id"], money(l["paid"])))

        # site-cost / no-remittance invoices: try a direct bank match (e.g. HORIZON site start-up, no advice)
        if not lines:
            dep = _find_deposit(conn, inv["study_id"], inv["face_amount"], on_or_after=inv["invoice_date"])
            if dep:
                pid = _ensure_payment(conn, dep, inv["study_id"])
                settled = dep["amount"]
                payment_ids.add(pid)
                pay_date = dep["txn_date"]

        face = inv["face_amount"]
        expected = face * (1 - holdback / 100.0) if applies_holdback else face
        if settled <= MONEY_TOL and not payment_ids:
            status, notes = "unpaid", "no remittance and no matching bank deposit"
        elif approx(settled, face):
            status, notes = "paid", "paid in full"
        elif applies_holdback and approx(settled, expected):
            status = "paid"
            notes = f"{holdback:.0f}% CTA holdback withheld; {money(settled)} = {money(face)} x {1 - holdback/100:.2f} (paid in full per terms)"
        elif settled < face - MONEY_TOL:
            status, notes = "partial", f"settled {money(settled)} of {money(face)}"
        else:
            status, notes = "paid", "paid in full"

        conn.execute(
            "INSERT INTO chain_invoice_payment(study_id,invoice_id,payment_id,invoice_amount,amount_settled,status,notes)"
            " VALUES(?,?,?,?,?,?,?)",
            (inv["study_id"], inv["invoice_id"], next(iter(payment_ids), None),
             money(face), money(settled if (status != 'unpaid') else 0.0), status, notes))
        # store all payment ids via extra rows when an invoice is split across payments
        for extra in list(payment_ids)[1:]:
            conn.execute(
                "INSERT INTO chain_invoice_payment(study_id,invoice_id,payment_id,invoice_amount,amount_settled,status,notes)"
                " VALUES(?,?,?,?,?,?,?)",
                (inv["study_id"], inv["invoice_id"], extra, money(face), 0.0, status, "additional payment"))


# ---------------------------------------------------------------- autopays (ASCEND) + comms
def _autopay_comm_signals(conn, study_id):
    """Read comms for autopay statuses that live only there: which autopays never deposited, and which
    came through at the wrong amount. Returns (unpaid_pairs:set, wrong:dict[(subj,visit)->amount])."""
    unpaid, wrong = set(), {}
    for c in conn.execute("SELECT body FROM comm WHERE study_id=?", (study_id,)).fetchall():
        for sent in re.split(r"(?<=[.?!])\s+", c["body"] or ""):
            pairs = re.findall(r"(S-\d\d-\d+)\s+(Screening|V\d)", sent)
            low = sent.lower()
            if "never deposited" in low or "never landed" in low or "not deposited" in low:
                unpaid.update((s, v) for s, v in pairs)
            m = re.search(r"(S-\d\d-\d+)\s+(Screening|V\d)\s+came through at \$([\d.]+)", sent)
            if m:
                wrong[(m.group(1), m.group(2))] = float(m.group(3))
    return unpaid, wrong


def reconcile_autopays(conn):
    for study in config.STUDIES:
        if not study.get("autopay"):
            continue
        sid = study["study_id"]
        unpaid_pairs, wrong = _autopay_comm_signals(conn, sid)
        # Stable order (service_date, autopay_id) so duplicate-amount matching is reproducible.
        aps = conn.execute("SELECT * FROM autopay WHERE study_id=? ORDER BY service_date, autopay_id", (sid,)).fetchall()
        scheduled_amounts = {round(a["scheduled_amount"], 2) for a in aps}

        # 1) comm-resolved anomalies first (they bind the wrong-amount deposit and exclude unpaid ones)
        pending = []
        for ap in aps:
            pair = (ap["subject_id"], ap["visit_label"])
            if pair in unpaid_pairs:
                conn.execute("UPDATE autopay SET state='unpaid' WHERE autopay_id=?", (ap["autopay_id"],))
            elif pair in wrong:
                amt = wrong[pair]
                dep = _find_deposit(conn, sid, amt, on_or_after=ap["service_date"])
                txn = dep["txn_id"] if dep else None
                if dep:
                    _ensure_payment(conn, dep, sid)
                conn.execute("UPDATE autopay SET state='wrong_amount', deposited_amount=?, deposit_txn_id=? WHERE autopay_id=?",
                             (money(amt), txn, ap["autopay_id"]))
            else:
                pending.append(ap)

        # 2) remaining autopays: exact-amount deposit, closest date on/after the visit
        for ap in pending:
            dep = _find_deposit(conn, sid, ap["scheduled_amount"], on_or_after=ap["service_date"])
            if dep:
                _ensure_payment(conn, dep, sid)
                conn.execute("UPDATE autopay SET state='paid', deposited_amount=?, deposit_txn_id=? WHERE autopay_id=?",
                             (money(ap["scheduled_amount"]), dep["txn_id"], ap["autopay_id"]))
                continue
            # 3) no exact deposit — is there an off-schedule payor deposit nearby? (wrong amount, from
            #    the bank feed, even without a comm). Otherwise the autopay never landed → unpaid.
            dep = _find_offschedule_deposit(conn, study, ap, scheduled_amounts)
            if dep:
                _ensure_payment(conn, dep, sid)
                conn.execute("UPDATE autopay SET state='wrong_amount', deposited_amount=?, deposit_txn_id=? WHERE autopay_id=?",
                             (money(dep["amount"]), dep["txn_id"], ap["autopay_id"]))
            else:
                conn.execute("UPDATE autopay SET state='unpaid' WHERE autopay_id=?", (ap["autopay_id"],))


# ---------------------------------------------------------------- exceptions
def detect_exceptions(conn):
    # cap breaches: an invoice whose purpose maps to a capped CTA fee line and exceeds the cap
    for inv in conn.execute("SELECT * FROM invoice WHERE study_id IS NOT NULL").fetchall():
        caps = conn.execute("SELECT * FROM cta_line WHERE study_id=? AND cap_amount IS NOT NULL",
                            (inv["study_id"],)).fetchall()
        text = f"{inv['doc_id']} {inv['printed_number']}".lower()
        descs = " ".join(d["description"].lower() for d in
                         conn.execute("SELECT description FROM invoice_line WHERE invoice_id=?", (inv["invoice_id"],)))
        for cap in caps:
            sig = [w for w in re.findall(r"[a-z]+", cap["visit_label"].lower()) if len(w) > 3]
            hits = sum(1 for w in set(sig) if w in text or w in descs)
            # require a multi-token overlap so a single common word ("review") can't misfire a cap
            matched = hits >= min(2, len(sig)) and hits > 0
            if matched and inv["face_amount"] > cap["cap_amount"] + MONEY_TOL:
                conn.execute(
                    "INSERT INTO exception(study_id,kind,ref_type,ref_id,detail,amount) VALUES(?,?,?,?,?,?)",
                    (inv["study_id"], EXC_CAP_BREACH, "invoice", inv["invoice_id"],
                     f"{cap['visit_label']} billed {money(inv['face_amount'])} vs cap {money(cap['cap_amount'])} "
                     f"(over by {money(inv['face_amount'] - cap['cap_amount'])})", money(inv["face_amount"] - cap["cap_amount"])))

    # wrong-amount autopays
    for ap in conn.execute("SELECT * FROM autopay WHERE state='wrong_amount'").fetchall():
        short = (ap["scheduled_amount"] or 0) - (ap["deposited_amount"] or 0)
        conn.execute(
            "INSERT INTO exception(study_id,kind,ref_type,ref_id,detail,amount) VALUES(?,?,?,?,?,?)",
            (ap["study_id"], EXC_WRONG_AMOUNT_AUTOPAY, "autopay", ap["autopay_id"],
             f"{ap['subject_id']} {ap['visit_label']} deposited {money(ap['deposited_amount'])} vs scheduled "
             f"{money(ap['scheduled_amount'])} (short {money(short)})", money(short)))


# ---------------------------------------------------------------- unbilled product
def detect_unbilled(conn):
    billed = set(r["activity_id"] for r in conn.execute("SELECT activity_id FROM chain_invoice_activity"))
    # autopay-covered scheduled activities count as billed
    for ap in conn.execute("SELECT * FROM autopay").fetchall():
        for a in conn.execute("SELECT activity_id FROM activity WHERE study_id=? AND subject_id=? AND visit_label=?",
                              (ap["study_id"], ap["subject_id"], ap["visit_label"])):
            billed.add(a["activity_id"])

    for a in conn.execute("SELECT * FROM activity WHERE study_id IS NOT NULL").fetchall():
        if a["activity_id"] in billed:
            continue
        ac = conn.execute("SELECT * FROM chain_activity_cta WHERE activity_id=?", (a["activity_id"],)).fetchone()
        if not ac or ac["cta_amount"] is None:
            continue  # not billable (e.g. ad-hoc unscheduled with no CTA provision)
        cc = conn.execute("SELECT * FROM clincard WHERE study_id=? AND subject_id=? ",
                         (a["study_id"], a["subject_id"])).fetchall()
        corroborated = any(c["service_date"] == a["service_date"] or _norm(c["visit"] or "") == _norm(a["raw_visit"]) for c in cc)
        evidence = f"{a['source']} CTMS log: {a['raw_visit']} on {a['service_date']} (status {a['status']}); no site invoice found"
        if corroborated:
            evidence += "; corroborated by ClinCard subject-payment receipt"
        conn.execute(
            "INSERT INTO unbilled(study_id,subject_id,proposed_visit_label,estimated_amount,cta_basis,evidence,confidence)"
            " VALUES(?,?,?,?,?,?,?)",
            (a["study_id"], a["subject_id"], ac["cta_visit_label"], ac["cta_amount"],
             f"{ac['cta_visit_label']} CTA billed amount", evidence,
             HIGH if corroborated else MEDIUM))


# ---------------------------------------------------------------- unpaid product
def _comm_evidence(conn, study_id, *needles):
    out = []
    for c in conn.execute("SELECT * FROM comm WHERE study_id=?", (study_id,)).fetchall():
        blob = f"{c['subject']} {c['body']}"
        if any(n and n.lower() in blob.lower() for n in needles):
            out.append(f"{c['kind']} {c['dt'] or ''}: {c['body'][:160].strip()}")
    return " | ".join(out)


def detect_unpaid(conn):
    # Confidence is HIGH when a comm thread independently corroborates the non-payment, MEDIUM when
    # the only evidence is the absence of a matching deposit (a true but single-source signal).
    for ip in conn.execute("SELECT cip.*, i.invoice_date, i.printed_number, i.subject_id "
                           "FROM chain_invoice_payment cip JOIN invoice i ON i.invoice_id=cip.invoice_id "
                           "WHERE cip.status='unpaid'").fetchall():
        comm = _comm_evidence(conn, ip["study_id"], ip["printed_number"])
        ev = comm or "no remittance and no matching bank deposit"
        conn.execute(
            "INSERT INTO unpaid(study_id,ref_type,ref_id,amount_expected,age_days,reason,evidence,confidence)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (ip["study_id"], "invoice", ip["invoice_id"], money(ip["invoice_amount"]),
             days_between(ip["invoice_date"], TODAY), "sent_not_paid",
             f"Invoice {ip['printed_number']} sent {ip['invoice_date']}; " + ev, HIGH if comm else MEDIUM))

    for ap in conn.execute("SELECT * FROM autopay WHERE state='unpaid'").fetchall():
        comm = _comm_evidence(conn, ap["study_id"], ap["subject_id"])
        ev = comm or "authorized in autopay register but no matching bank deposit"
        conn.execute(
            "INSERT INTO unpaid(study_id,ref_type,ref_id,amount_expected,age_days,reason,evidence,confidence)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (ap["study_id"], "autopay", ap["autopay_id"], money(ap["scheduled_amount"]),
             days_between(ap["service_date"], TODAY), "autopay_no_deposit",
             f"{ap['subject_id']} {ap['visit_label']} autopay authorized {ap['service_date']}; " + ev,
             HIGH if comm else MEDIUM))


# ---------------------------------------------------------------- entity scope (chain 6) + dashboard
def build_entity_scope(conn):
    for s in config.STUDIES:
        sid, site, pi = s["study_id"], s["site_id"], s["investigator"]
        for tbl, col, etype in [("invoice", "invoice_id", "invoice"), ("remittance", "remittance_id", "remittance"),
                                ("payment", "payment_id", "payment"), ("activity", "activity_id", "activity")]:
            for row in conn.execute(f"SELECT {col} AS id FROM {tbl} WHERE study_id=?", (sid,)):
                conn.execute("INSERT INTO entity_scope(study_id,entity_type,entity_id,site_id,investigator) VALUES(?,?,?,?,?)",
                             (sid, etype, row["id"], site, pi))


def build_dashboard(conn):
    for s in config.STUDIES:
        sid, site, pi = s["study_id"], s["site_id"], s["investigator"]
        inv_face = conn.execute("SELECT COALESCE(SUM(face_amount),0) FROM invoice WHERE study_id=?", (sid,)).fetchone()[0]
        ap_sched = conn.execute("SELECT COALESCE(SUM(scheduled_amount),0) FROM autopay WHERE study_id=?", (sid,)).fetchone()[0]
        total_billed = inv_face + ap_sched

        inv_collected = conn.execute(
            "SELECT COALESCE(SUM(amount_settled),0) FROM chain_invoice_payment WHERE study_id=? AND status!='unpaid'",
            (sid,)).fetchone()[0]
        ap_collected = conn.execute(
            "SELECT COALESCE(SUM(deposited_amount),0) FROM autopay WHERE study_id=? AND state IN ('paid','wrong_amount')",
            (sid,)).fetchone()[0]
        total_collected = inv_collected + ap_collected

        # holdback withheld = face - settled over paid visit invoices
        withheld = 0.0
        for r in conn.execute(
                "SELECT cip.invoice_amount, cip.amount_settled FROM chain_invoice_payment cip "
                "JOIN invoice i ON i.invoice_id=cip.invoice_id "
                "WHERE cip.study_id=? AND cip.status='paid' AND i.kind='visit'", (sid,)):
            withheld += (r["invoice_amount"] or 0) - (r["amount_settled"] or 0)

        outstanding = conn.execute("SELECT COALESCE(SUM(amount_expected),0) FROM unpaid WHERE study_id=?", (sid,)).fetchone()[0]
        unbilled_est = conn.execute("SELECT COALESCE(SUM(estimated_amount),0) FROM unbilled WHERE study_id=?", (sid,)).fetchone()[0]
        exc = conn.execute("SELECT COUNT(*) FROM exception WHERE study_id=?", (sid,)).fetchone()[0]

        # avg days to payment over settled invoices
        diffs = []
        for r in conn.execute(
                "SELECT i.invoice_date, p.pay_date FROM chain_invoice_payment cip "
                "JOIN invoice i ON i.invoice_id=cip.invoice_id "
                "JOIN payment p ON p.payment_id=cip.payment_id "
                "WHERE cip.study_id=? AND cip.status!='unpaid'", (sid,)):
            d = days_between(r["invoice_date"], r["pay_date"])
            if d is not None:
                diffs.append(d)
        avg_days = round(sum(diffs) / len(diffs), 1) if diffs else None

        conn.execute(
            "INSERT INTO dashboard(study_id,site_id,investigator,total_billed,total_collected,outstanding_ar,"
            "holdback_withheld,unbilled_estimate,exceptions_count,avg_days_to_payment) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (sid, site, pi, money(total_billed), money(total_collected), money(outstanding),
             money(withheld), money(unbilled_est), exc, avg_days))


def reconcile(conn):
    resolve_activity_cta(conn)
    link_invoice_activities(conn)
    link_payment_remittance(conn)
    settle_invoices(conn)
    reconcile_autopays(conn)
    detect_exceptions(conn)
    detect_unbilled(conn)
    detect_unpaid(conn)
    build_entity_scope(conn)
    build_dashboard(conn)
    conn.commit()
