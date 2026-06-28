"""Post-reconciliation invariants — prove the books balance before anyone trusts the numbers.

Two checks the reviewer asked for, run after `reconcile()`:

1. **Dashboard tie-out.** For each study the ledger must balance:

       total_billed == total_collected + outstanding_ar + holdback_withheld + cash_exceptions

   where `cash_exceptions` is the sum of *cash-discrepancy* exception amounts (a wrong-amount
   autopay leaves a gap equal to its shortfall). *Compliance* exceptions — e.g. a cap breach on an
   invoice that was nonetheless paid in full — move no extra cash, so they are deliberately excluded
   (see config.EXCEPTION_KINDS). Any residual the exceptions don't explain is a real bug.

2. **Bank-feed audit.** Every positive deposit that scopes to a study by payor should reconcile to
   an invoice or an autopay. The ones that don't are surfaced and classified — a same-amount
   near-date *duplicate*, a *stale* deposit from a prior year with no live obligation, or genuinely
   *unexplained* money a human should chase. (Off-schedule deposits that *did* reconcile — e.g. a
   $627.55 autopay against a $685.40 schedule — are already booked as exceptions, not here.)

These back `make validate`, the `/validate` HTTP endpoint, and a unit test, so a regression that
silently unbalances a study fails loudly instead of shipping.
"""
import datetime

from . import config
from .config import CASH_EXCEPTION_KINDS, TIEOUT_TOL

# A deposit this many days from a matched deposit of the same amount is treated as a duplicate.
DUP_WINDOW_DAYS = 7


def _days(d0, d1):
    try:
        return (datetime.date.fromisoformat(d1) - datetime.date.fromisoformat(d0)).days
    except (TypeError, ValueError):
        return None


def tieout(conn, study_id):
    """Return the tie-out balance for one study and whether it reconciles within tolerance."""
    d = conn.execute("SELECT * FROM dashboard WHERE study_id=?", (study_id,)).fetchone()
    placeholders = ",".join("?" * len(CASH_EXCEPTION_KINDS))
    cash_exc = conn.execute(
        f"SELECT COALESCE(SUM(amount),0) AS s FROM exception WHERE study_id=? AND kind IN ({placeholders})",
        (study_id, *CASH_EXCEPTION_KINDS)).fetchone()["s"]

    billed, collected = d["total_billed"], d["total_collected"]
    outstanding, holdback = d["outstanding_ar"], d["holdback_withheld"]
    residual = round(billed - (collected + outstanding + holdback), 2)
    unexplained = round(residual - cash_exc, 2)
    return {
        "study_id": study_id,
        "total_billed": billed,
        "accounted_for": round(collected + outstanding + holdback + cash_exc, 2),
        "total_collected": collected,
        "outstanding_ar": outstanding,
        "holdback_withheld": holdback,
        "cash_exceptions": round(cash_exc, 2),
        "residual": residual,            # billed - (collected + outstanding + holdback)
        "unexplained": unexplained,      # residual the exceptions do NOT account for; should be ~0
        "balanced": abs(unexplained) <= TIEOUT_TOL,
    }


def bank_audit(conn, study_id=None):
    """Positive deposits that scope to a study by payor but never reconciled, each classified.

    Deposits whose payor maps to no study (other sponsors, interest, operating income) are not the
    site's receivables and are omitted — this is strictly about money that *looks* like ours yet
    didn't land on a chain.
    """
    rows = conn.execute("SELECT * FROM bank_txn WHERE amount>0 ORDER BY txn_date").fetchall()
    matched_dates_by_amt = {}
    for t in rows:
        if t["matched"]:
            matched_dates_by_amt.setdefault(round(t["amount"], 2), []).append(t["txn_date"])

    out = []
    for t in rows:
        if t["matched"]:
            continue
        sid = config.study_by_payor(t["name"])
        if sid is None or (study_id and sid != study_id):
            continue
        amt = round(t["amount"], 2)
        near = [d for d in matched_dates_by_amt.get(amt, [])
                if (_days(d, t["txn_date"]) is not None and abs(_days(d, t["txn_date"])) <= DUP_WINDOW_DAYS)]
        if near:
            kind = "duplicate"
            note = f"same amount {amt} as a reconciled deposit on {near[0]} within {DUP_WINDOW_DAYS}d — likely double-posted; excluded from collections"
        else:
            # stale if it predates this study's earliest reconciled cash by more than a year
            earliest = conn.execute("SELECT MIN(pay_date) AS m FROM payment WHERE study_id=?", (sid,)).fetchone()["m"]
            gap = _days(t["txn_date"], earliest) if earliest else None
            if gap is not None and gap > 365:
                kind = "stale"
                note = f"{gap}d before this study's earliest reconciled deposit ({earliest}) — no live obligation; excluded"
            else:
                kind = "unexplained"
                note = "scopes to this study by payor but matches no invoice or autopay — needs review"
        out.append({
            "txn_id": t["txn_id"], "study_id": sid, "date": t["txn_date"],
            "name": t["name"], "amount": amt, "classification": kind, "note": note,
        })
    return out


def validate_all(conn):
    """Run every invariant and return a single report with an overall pass/fail."""
    tie = [tieout(conn, s["study_id"]) for s in config.STUDIES]
    audit = bank_audit(conn)
    unexplained_deposits = [a for a in audit if a["classification"] == "unexplained"]
    ok = all(t["balanced"] for t in tie) and not unexplained_deposits
    return {
        "ok": ok,
        "tieout": tie,
        "bank_audit": audit,
        "summary": {
            "studies_balanced": sum(1 for t in tie if t["balanced"]),
            "studies_total": len(tie),
            "deposits_flagged": len(audit),
            "deposits_unexplained": len(unexplained_deposits),
        },
    }


def format_report(report):
    """Human-readable rendering for the CLI / `make validate`."""
    lines = ["", "=" * 64, "TIE-OUT  (billed = collected + outstanding + holdback + cash exceptions)"]
    for t in report["tieout"]:
        mark = "✓" if t["balanced"] else "✗"
        lines.append(
            f"  [{mark}] {t['study_id']:12} billed {t['total_billed']:>11.2f} = "
            f"collected {t['total_collected']:.2f} + AR {t['outstanding_ar']:.2f} + "
            f"holdback {t['holdback_withheld']:.2f} + exc {t['cash_exceptions']:.2f}"
            + ("" if t["balanced"] else f"   UNEXPLAINED {t['unexplained']:.2f}"))
    lines += ["", "BANK-FEED AUDIT  (study-scoped deposits that did not reconcile)"]
    if report["bank_audit"]:
        for a in report["bank_audit"]:
            lines.append(f"  [{a['classification']:11}] {a['txn_id']:8} {a['date']} {a['amount']:>10.2f}  {a['name'][:24]}")
    else:
        lines.append("  (none — every study-scoped deposit reconciled)")
    s = report["summary"]
    lines += ["", "=" * 64,
              f"VALIDATION: {'PASS' if report['ok'] else 'FAIL'} — "
              f"{s['studies_balanced']}/{s['studies_total']} studies balanced, "
              f"{s['deposits_flagged']} deposit(s) flagged "
              f"({s['deposits_unexplained']} unexplained)"]
    return "\n".join(lines)
