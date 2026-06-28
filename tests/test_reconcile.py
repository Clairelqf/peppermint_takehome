"""Unit tests for the reconciliation engine — one per hard case. Builds the store once from the
committed extraction cache and asserts the resolved chains/products. Run: `make test`."""
import os
import tempfile
import unittest
from pathlib import Path

from service import pipeline, emit, validate, db, reconcile, ingest, config
from service.config import BY_ID


def _find(rows, **kv):
    for r in rows:
        if all(str(r.get(k)) == str(v) or (isinstance(r.get(k), str) and str(v) in r[k]) for k, v in kv.items()):
            return r
    return None


class Recon(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn = pipeline.build()
        cls.ch = {sid: emit.chains(cls.conn, sid) for sid in BY_ID}
        cls.dash = {sid: emit.dashboard(cls.conn, sid) for sid in BY_ID}
        cls.unbilled = {sid: emit.unbilled(cls.conn, sid) for sid in BY_ID}
        cls.unpaid = {sid: emit.unpaid(cls.conn, sid) for sid in BY_ID}

    # hard case #1 — holdback is paid-in-full, not a shortfall
    def test_holdback_paid_in_full(self):
        r = _find(self.ch["MRD-204-017"]["invoice_to_payment"], invoice_id="INV-002_S-12-002")
        self.assertEqual(r["status"], "paid")
        self.assertAlmostEqual(r["amount_settled"], 1937.82, places=2)
        self.assertAlmostEqual(self.dash["MRD-204-017"]["holdback_withheld"], 3328.75, delta=1.0)

    # hard case #2 — one payment splits across many invoices via the remittance
    def test_one_payment_many_invoices(self):
        r2a = _find(self.ch["MRD-204-017"]["remittance_to_activities"], remittance_id="R-001_Ledger_Run")
        self.assertEqual(len(r2a["lines"]), 4)

    # hard case #3 — reused invoice numbers are distinct surrogates across studies
    def test_reused_invoice_numbers(self):
        h = _find(self.ch["MRD-204-017"]["invoice_to_payment"], invoice_id="INV-001_S-12-001")
        n = _find(self.ch["CLX-115-300"]["invoice_to_payment"], invoice_id="INV-001_S-03-001")
        self.assertIsNotNone(h)
        self.assertIsNotNone(n)
        self.assertNotEqual(h["invoice_id"], n["invoice_id"])

    # hard case #4 — overhead means invoiced total != contracted; match the line anyway
    def test_overhead_match(self):
        a2c = _find(self.ch["MRD-204-017"]["activity_to_cta"], cta_visit_label="Screening+TVU")
        self.assertAlmostEqual(a2c["cta_amount"], 2983.75, places=2)

    # hard case #5 — unbilled work surfaced (and corroborated by ClinCard)
    def test_unbilled_present(self):
        subs = {u["subject_id"] for u in self.unbilled["MRD-204-017"]}
        self.assertIn("S-12-037", subs)
        self.assertIn("S-03-002", {u["subject_id"] for u in self.unbilled["CLX-115-300"]})

    # hard case #6 — autopay authorized but never deposited is unpaid; wrong-amount is NOT
    def test_unpaid_autopay_vs_wrong_amount(self):
        amounts = {round(u["amount_expected"], 2) for u in self.unpaid["VTX-330-201"]}
        self.assertEqual(amounts, {523.10, 418.75})
        # the wrong-amount autopay must NOT appear in unpaid
        self.assertNotIn(627.55, amounts)
        self.assertGreaterEqual(self.dash["VTX-330-201"]["exceptions_count"], 1)

    # discipline — ad-hoc unscheduled visit with no CTA provision is not billable / not unbilled
    def test_no_provision_not_unbilled(self):
        a2c = _find(self.ch["VTX-330-201"]["activity_to_cta"], activity_id="A-2U3")
        self.assertIsNone(a2c["cta_amount"])

    # hard case #7 — unpaid invoice status only lives in comms
    def test_unpaid_invoice_from_comms(self):
        u = _find(self.unpaid["MRD-204-017"], ref_type="invoice")
        self.assertIn("INV-105", u["ref_id"])
        self.assertAlmostEqual(u["amount_expected"], 13061.60, places=2)
        self.assertIn("partial", u["evidence"].lower())  # comm evidence pulled in

    # hard case #9 — mislabeled study code outvoted by subject + pay-chain
    def test_mislabeled_code_scoped_by_content(self):
        scope = _find(self.ch["MRD-204-017"]["entity_scope"], entity_id="INV-021_S-12-021")
        self.assertIsNotNone(scope)  # INV-021 prints VTX but belongs to HORIZON
        self.assertIsNone(_find(self.ch["VTX-330-201"]["entity_scope"], entity_id="INV-021_S-12-021"))

    # ClinCard subject-id typo normalized (S-19-039 -> S-12-039)
    def test_clincard_typo_normalized(self):
        self.assertIn("S-12-039", {u["subject_id"] for u in self.unbilled["MRD-204-017"]})

    # dashboard anchors
    def test_dashboard_totals(self):
        self.assertAlmostEqual(self.dash["VTX-330-201"]["total_billed"], 21093.40, delta=1.0)
        self.assertAlmostEqual(self.dash["CLX-115-300"]["total_collected"], 8806.30, delta=1.0)
        self.assertAlmostEqual(self.dash["MRD-204-017"]["outstanding_ar"], 13061.60, delta=1.0)

    # tie-out — every study's ledger must balance, and the ASCEND gap must be exactly the
    # wrong-amount autopay shortfall (billed = collected + outstanding + holdback + cash exceptions)
    def test_dashboard_ties_out(self):
        report = validate.validate_all(self.conn)
        for t in report["tieout"]:
            self.assertTrue(t["balanced"], f"{t['study_id']} unbalanced by {t['unexplained']}: {t}")
        ascend = next(t for t in report["tieout"] if t["study_id"] == "VTX-330-201")
        self.assertAlmostEqual(ascend["residual"], 57.85, places=2)       # the gap
        self.assertAlmostEqual(ascend["cash_exceptions"], 57.85, places=2)  # explained by AP-006
        self.assertTrue(report["ok"])

    # bank-feed audit — the known noise deposits are surfaced and classified, none left unexplained
    def test_bank_audit_flags_noise(self):
        audit = validate.bank_audit(self.conn)
        by_txn = {a["txn_id"]: a for a in audit}
        self.assertEqual(by_txn["PL-N2"]["classification"], "duplicate")   # dup $685.40 Vantix
        self.assertEqual(by_txn["BT-N2"]["classification"], "stale")        # 2023 Calyx, no live obligation
        self.assertFalse([a for a in audit if a["classification"] == "unexplained"])


class Caps(unittest.TestCase):
    """A cap declared in rules.caps[] (not as a site fee) must still be enforced."""

    def test_non_site_fee_cap_enforced(self):
        conn = db.connect(":memory:")
        db.init_db(conn)
        conn.execute("INSERT INTO study(study_id,slug) VALUES('TST-1','t')")
        # a cap line that is NOT a site fee — exactly what load_ctas writes for an unmatched rules.caps entry
        conn.execute("INSERT INTO cta_line(id,study_id,visit_label,kind,cap_amount) "
                     "VALUES('TST-1:CTA:cap:chart','TST-1','Chart Review',?,?)", ("cap", 3000.0))
        conn.execute("INSERT INTO invoice(invoice_id,study_id,printed_number,face_amount,doc_id) "
                     "VALUES('I1','TST-1','INV-9',3500.0,'I1')")
        conn.execute("INSERT INTO invoice_line(invoice_id,description,amount) "
                     "VALUES('I1','Chart Review services',3500.0)")
        conn.commit()
        reconcile.detect_exceptions(conn)
        rows = conn.execute("SELECT kind,amount FROM exception WHERE study_id='TST-1'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "cap_breach")
        self.assertAlmostEqual(rows[0]["amount"], 500.0, places=2)
        conn.close()


class DepositMatching(unittest.TestCase):
    """Robust matching for duplicate amounts / wrong-amount autopays from the bank feed alone."""

    def setUp(self):
        self.conn = db.connect(":memory:")
        db.init_db(self.conn)
        self.study = {"payor_aliases": ["vantix"], "portals": ["eclinicalgps"]}

    def tearDown(self):
        self.conn.close()

    def test_offschedule_deposit_is_wrong_amount(self):
        # a $950 Vantix deposit 5 days after a $1000 visit, with no exact $1000 deposit, is a
        # wrong-amount payment — detected without any comm describing it
        self.conn.execute("INSERT INTO bank_txn(txn_id,txn_date,name,amount) "
                          "VALUES('D1','2026-02-15','VANTIX BIOSCIENCES',950.0)")
        self.conn.commit()
        ap = {"service_date": "2026-02-10", "scheduled_amount": 1000.0}
        dep = reconcile._find_offschedule_deposit(self.conn, self.study, ap, {1000.0})
        self.assertIsNotNone(dep)
        self.assertEqual(dep["txn_id"], "D1")

    def test_onschedule_deposit_is_not_wrong_amount(self):
        # a deposit that matches a scheduled amount belongs to some visit, never a wrong-amount poach
        self.conn.execute("INSERT INTO bank_txn(txn_id,txn_date,name,amount) "
                          "VALUES('D1','2026-02-15','VANTIX BIOSCIENCES',1000.0)")
        self.conn.commit()
        ap = {"service_date": "2026-02-10", "scheduled_amount": 1000.0}
        self.assertIsNone(reconcile._find_offschedule_deposit(self.conn, self.study, ap, {1000.0}))

    def test_deposit_tiebreak_is_deterministic(self):
        # two identical deposits on the same date — the lower txn_id is always chosen, leaving the dup
        for tid in ("PL-B", "PL-A"):
            self.conn.execute("INSERT INTO bank_txn(txn_id,txn_date,name,amount) "
                              "VALUES(?,?,?,?)", (tid, "2026-01-15", "VANTIX", 685.40))
        self.conn.commit()
        dep = reconcile._find_deposit(self.conn, "VTX-330-201", 685.40, on_or_after="2026-01-12")
        self.assertEqual(dep["txn_id"], "PL-A")


class FourthVendor(unittest.TestCase):
    """A fourth CTMS vendor must onboard via config alone — no change to the ingest/reconcile code."""

    def test_new_ctms_vendor_is_config_only(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "newctms_export.csv"), "w") as f:
            f.write("pid,visit,dt,state\nS-44-001,Baseline,2026-05-01,Done\n")
        adapter = {"source": "NewCTMS", "file": "newctms_export.csv",
                   "id_template": "{subject}|{date}|{visit_slug}",
                   "cols": {"subject": "pid", "visit": "visit", "date": "dt", "status": "state"}}
        conn = db.connect(":memory:")
        db.init_db(conn)
        orig_dir, orig_adapters = ingest.DATA_DIR, config.CTMS_ADAPTERS
        try:
            ingest.DATA_DIR = Path(d)
            config.CTMS_ADAPTERS = [adapter]   # the ONLY thing added to support the new vendor
            ingest.load_ctms(conn)
        finally:
            ingest.DATA_DIR, config.CTMS_ADAPTERS = orig_dir, orig_adapters
        rows = conn.execute("SELECT subject_id,raw_visit,source,status FROM activity").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "NewCTMS")
        self.assertEqual(rows[0]["subject_id"], "S-44-001")
        self.assertEqual(rows[0]["status"], "Done")
        conn.close()


if __name__ == "__main__":
    unittest.main()
