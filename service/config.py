"""Tenant configuration and classification signals.

These are the three trials and the *content* signals used to scope each document to one of them
(subject-id prefix, payor/CRO name, payment portal, printed study code). The site+investigator are
intentionally NOT trusted to disambiguate, because HORIZON and ASCEND share site ARP-12 and PI Elena
Park (hard case #9). Reconciliation logic itself is generic — only the cast of tenants lives here.
"""

# Money comparison tolerance (cents of rounding in the source documents).
MONEY_TOL = 0.5
# Tolerance for the aggregate dashboard tie-out, which accumulates rounding over many line items.
TIEOUT_TOL = 1.00

# Exception taxonomy. A "cash" exception leaves a measurable hole in the billed-vs-collected
# identity — its `amount` is the cash shortfall (e.g. an autopay that deposited $57.85 short). A
# "compliance" exception is a policy violation on money that still moved exactly as booked — its
# `amount` is the over-/under-contract delta (e.g. an invoice billed over a CTA cap but paid in
# full), so it must NOT be counted in the cash tie-out. The validator relies on this split.
EXCEPTION_KINDS = {
    "wrong_amount_autopay": "cash",
    "short_payment": "cash",
    "cap_breach": "compliance",
}
CASH_EXCEPTION_KINDS = tuple(k for k, v in EXCEPTION_KINDS.items() if v == "cash")
COMPLIANCE_EXCEPTION_KINDS = tuple(k for k, v in EXCEPTION_KINDS.items() if v == "compliance")

# Named exception kinds (use these, not string literals, so the taxonomy stays the single source).
EXC_WRONG_AMOUNT_AUTOPAY = "wrong_amount_autopay"
EXC_CAP_BREACH = "cap_breach"

# Confidence levels, used consistently across activity→CTA, unbilled, and unpaid:
#   HIGH   — corroborated by a second independent source (CTA exact match, ClinCard, a comm thread)
#   MEDIUM — a single source or a fuzzy/heuristic match
#   LOW    — no provision / no signal (typically yields a null amount)
HIGH, MEDIUM, LOW = "HIGH", "MEDIUM", "LOW"

STUDIES = [
    {
        "study_id": "MRD-204-017", "slug": "study-01-horizon", "protocol": "HORIZON",
        "sponsor": "Meridian Therapeutics", "cro": "Cordis Clinical",
        "site_id": "ARP-12", "investigator": "Elena Park",
        "subject_prefix": "S-12",
        "payor_aliases": ["meridian", "cordis"],
        "portals": ["ledger run", "ledger_run", "ledger"],
        "cta_doc": "CTA_MRD-204-017", "autopay": False,
    },
    {
        "study_id": "VTX-330-201", "slug": "study-02-ascend", "protocol": "ASCEND",
        "sponsor": "Vantix Biosciences", "cro": None,
        "site_id": "ARP-12", "investigator": "Elena Park",
        "subject_prefix": "S-33",
        "payor_aliases": ["vantix"],
        "portals": ["eclinicalgps", "eclinical gps"],
        "cta_doc": "CTA_VTX-330-201", "autopay": True,
    },
    {
        "study_id": "CLX-115-300", "slug": "study-03-northstar", "protocol": "NORTHSTAR",
        "sponsor": "Calyx Pharma", "cro": None,
        "site_id": "ARP-03", "investigator": "Dana Whitfield",
        "subject_prefix": "S-03",
        "payor_aliases": ["calyx", "ramp"],
        "portals": ["ramp"],
        "cta_doc": "CTA_CLX-115-300", "autopay": False,
    },
]

SLUGS = [s["slug"] for s in STUDIES]
BY_ID = {s["study_id"]: s for s in STUDIES}
BY_SLUG = {s["slug"]: s for s in STUDIES}

# ---------------------------------------------------------------- vendor adapters (declarative)
# Every vendor-specific column layout lives here as data, so the ingest/reconcile code stays generic.
# Onboarding a FOURTH CTMS, portal, or autopay source is a new entry below — no engine change.

# CTMS exports → activity rows. `cols` maps our fields onto each vendor's columns. `id_col` uses the
# vendor's own stable ref as the surrogate id; otherwise `id_template` builds one. `status` reads a
# column; `status_const` hard-codes one when the export has none. `unscheduled_category` names a
# column whose value "UNSCHEDULED" marks an unscheduled activity (in addition to the visit name).
CTMS_ADAPTERS = [
    {"source": "RealTime", "file": "realtime_visit_log.csv",
     "id_template": "{subject}|{date}|{visit_slug}",
     "cols": {"subject": "SubjectID", "visit": "VisitName", "date": "VisitDate", "status": "VisitStatus"}},
    {"source": "CRIO", "file": "crio_activities.csv",
     "id_col": "activity_ref", "status_const": "Completed", "unscheduled_category": "category",
     "cols": {"subject": "patient_id", "visit": "visit_name", "date": "service_date",
              "procedure": "activity_name"}},
    {"source": "ClinicalConductor", "file": "clinical_conductor_visits.csv",
     "id_template": "{subject}|{date}|{visit_slug}",
     "cols": {"subject": "Subject", "visit": "ProtocolVisit", "date": "VisitDate", "status": "Status"}},
]

# Portal bill-pay registers → portal_register rows. `method_const` supplies a method when absent.
PORTAL_ADAPTERS = [
    {"portal": "Ledger Run", "file": "ledger_run_payment_register.csv",
     "cols": {"reference": "Reference", "posted_date": "PostedDate", "payor": "Payor",
              "method": "Method", "amount": "Amount"}},
    {"portal": "Ramp", "file": "ramp_bill_pay_register.csv", "method_const": "ACH",
     "cols": {"reference": "RampRef", "posted_date": "Date", "payor": "Vendor", "amount": "Amount"}},
]

# Autopay registers → autopay rows.
AUTOPAY_ADAPTERS = [
    {"portal": "eClinicalGPS", "file": "eclinicalgps_autopay_register.csv",
     "cols": {"autopay_id": "AutopayID", "subject": "SubjectID", "visit": "Visit",
              "date": "ServiceDate", "amount": "ScheduledAmount", "status": "Status"}},
]

# Free-text CTMS visit name → CTA visit label, per study. Data, not logic: a new study/vendor's
# naming quirks are added here, never in the reconcile engine. Anything unlisted falls back to exact
# then fuzzy token matching, so unseen names still resolve. The two sentinels are engine-understood:
#   __NONE__ — an unscheduled visit with no CTA provision (not billable)
#   __HEMA__ — an unscheduled repeat-hematology draw billed at the per-procedure CTA line
VISIT_SYNONYMS = {
    "MRD-204-017": {
        "screening visit (incl. ultrasound)": "Screening+TVU",
        "screening visit": "Screening",
        "ultrasound visit": "TVU",
        "dxa scan": "DXA",
        "imaging visit": "Imaging",
        "unscheduled lab draw": "UnschLab",
        "unscheduled visit": "UnschVisit",
    },
    "VTX-330-201": {
        "screening": "Screening", "v1": "V1", "v2": "V2", "v3": "V3", "v4": "V4",
        "unsch repeat hematology": "__HEMA__", "unscheduled repeat hematology": "__HEMA__",
        "repeat hematology": "__HEMA__", "[ad hoc] unscheduled visit": "__NONE__",
    },
    "CLX-115-300": {
        "screening visit": "Screening Visit", "visit 1": "Visit 1",
        "visit 2": "Visit 2", "visit 3": "Visit 3",
    },
}


def study_by_subject(subject_id):
    """Strongest single signal: the subject-id prefix (S-12 / S-33 / S-03)."""
    if not subject_id:
        return None
    for s in STUDIES:
        if subject_id.upper().startswith(s["subject_prefix"]):
            return s["study_id"]
    return None


def study_by_payor(name):
    """Payor / CRO / portal name -> study (Meridian|Cordis -> HORIZON, Vantix -> ASCEND, Calyx|Ramp -> NORTHSTAR)."""
    if not name:
        return None
    low = name.lower()
    for s in STUDIES:
        if any(a in low for a in s["payor_aliases"]) or any(p in low for p in s["portals"]):
            return s["study_id"]
    return None


def study_by_code(code):
    if not code:
        return None
    return code if code in BY_ID else None
