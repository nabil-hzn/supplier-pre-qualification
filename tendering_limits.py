"""
Static grade -> tendering limit mapping for BCA-registered workheads, per
BCA's published Tendering Limits table (CRS / FM / SY registries), valid
1 Jul 2025 - 30 Jun 2027:
https://www1.bca.gov.sg/growth-and-transformation/procurement/registration-of-built-environment-firms/tendering-limits/crs-fm-and-sy-registries-tendering-limits/

Grade codes are unique across registries (A/B/C = CW01/CW02 construction
workheads; L = specialist CR/ME workheads, FM02-04, and the SY registry,
all sharing identical limits; M = FM01), so a single grade -> limit table
works regardless of which workhead the grade belongs to — no need to also
know the workhead code.
"""

import re

_LIMITS = {
    "A1": "Unlimited",
    "A2": "S$105 million",
    "B1": "S$50 million",
    "B2": "S$16 million",
    "C1": "S$5 million",
    "C2": "S$1.6 million",
    "C3": "S$0.8 million",
    "L6": "Unlimited",
    "L5": "S$16 million",
    "L4": "S$8 million",
    "L3": "S$5 million",
    "L2": "S$1.6 million",
    "L1": "S$0.8 million",
    "M1": "Unlimited",
    "M2": "S$30 million",
    "M3": "S$10 million",
    "M4": "S$1 million",
}

_GRADE_RE = re.compile(r"\b(A1|A2|B1|B2|C1|C2|C3|L1|L2|L3|L4|L5|L6|M1|M2|M3|M4)\b")
_SINGLE_GRADE_RE = re.compile(r"SINGLE\s*GRADE")


def tendering_limit_for_grade(grade):
    """Returns the tendering limit for a BCA grade (e.g. "L4" -> "S$8
    million"), tolerant of surrounding text (e.g. "Grade L4"). Returns
    "Unlimited" for "Single Grade" workheads, "—" for blank/unrecognized
    grades."""
    text = (grade or "").upper()
    if _SINGLE_GRADE_RE.search(text):
        return "Unlimited"
    match = _GRADE_RE.search(text)
    return _LIMITS[match.group(1)] if match else "—"


def has_tendering_limit(grade):
    """True if `grade` is a standard graded/single-grade registration with
    a real tendering limit (per tendering_limit_for_grade). False for
    non-graded registrations such as BCA Public Sector Consultant Panel
    workheads ("Panel (Panel 1)") or "BCA Accredited Checker" — these are
    subject to periodic renewal rather than a fixed expiry, so callers
    should not apply expiry-based filtering to them."""
    return tendering_limit_for_grade(grade) != "—"
