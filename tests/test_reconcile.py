"""Unit tests for the reconciliation engine — one per hard case. Builds the store once from the
committed extraction cache and asserts the resolved chains/products. Run: `make test`."""
import unittest

from service import pipeline, emit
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


if __name__ == "__main__":
    unittest.main()
