"""Tenant configuration and classification signals.

These are the three trials and the *content* signals used to scope each document to one of them
(subject-id prefix, payor/CRO name, payment portal, printed study code). The site+investigator are
intentionally NOT trusted to disambiguate, because HORIZON and ASCEND share site ARP-12 and PI Elena
Park (hard case #9). Reconciliation logic itself is generic — only the cast of tenants lives here.
"""

# Money comparison tolerance (cents of rounding in the source documents).
MONEY_TOL = 0.5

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
