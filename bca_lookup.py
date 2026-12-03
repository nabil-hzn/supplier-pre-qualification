"""
Looks up a company's BCA-registered contractor workheads (workhead,
description, grade, expiry date) via the Gemini API with Google Search
grounding, cross-checked in the background against BCA's official
"Listing of Registered Contractors" open dataset on data.gov.sg.

History (2026-08-31, same day, three iterations):
1. Started as this Gemini-grounded approach (ported from the original
   notebook script).
2. Rewritten to use ONLY the data.gov.sg dataset, after confirming Gemini
   fabricated a workhead registration for UEN 200201858H that doesn't
   exist at all (BCA's contractor directory is a query-driven form, not a
   crawlable page, so grounding had nothing real to find and the model
   invented a plausible table instead of reporting "not found").
3. Reverted back to Gemini as primary (this version), after discovering
   the dataset itself is unreliable in the other direction: for UEN
   197803309M the dataset was missing an entire real workhead (ME01) and
   had every expiry date wrong by a full 3-year registration cycle
   (2026 vs the live site's real 2029), while Gemini's grounded answer for
   that same UEN matched the live BCA site exactly.

Neither source is fully trustworthy alone — Gemini can occasionally
fabricate a registration from nothing; the dataset can be stale/incomplete
for real, currently-registered companies. Per explicit user decision:
Gemini stays primary (what's shown to users), and the dataset is queried
in the background purely as a sanity check — a mismatch is logged for
manual review, never used to silently override or suppress Gemini's
answer.

Expired workheads (per Gemini's OWN expiryDate, parsed by _parse_expiry) are
filtered out of what's returned — unlike the earlier data.gov.sg-only
iteration, this is now safe to do: Gemini's expiry dates have been shown to
match the live BCA site (see point 3 above), unlike the dataset's, which
lag by a registration cycle or more.

https://data.gov.sg/datasets/d_dcda79be4aded5f9e769b8e23ff69b47/view
"""

import datetime
import logging
import re

import requests
from google.genai import types

from gemini_client import MODEL, get_client
from tendering_limits import has_tendering_limit

logger = logging.getLogger(__name__)


_HEADER_ALIASES = {
    "workhead": {"workhead", "work head", "workheads", "cw"},
    "description": {"description", "desc", "work description"},
    "grade": {"grade", "workhead grade", "contractor grade"},
    "expiryDate": {"expiry date", "expiry", "expiration date", "expiration", "valid until", "validity"},
}

_SEPARATOR_RE = re.compile(r"^\|[\s:\-|]+\|$")
_BOLD_RE = re.compile(r"\*\*")

# Real BCA workhead codes are short letters+digits (CW01, CR06, ME05,
# FM03, SY6, ...) — used to filter out non-code text Gemini sometimes
# puts in the workhead cell instead of leaving the table empty.
_VALID_WORKHEAD_RE = re.compile(r"^[A-Z]{1,3}\d{1,3}$")


def _clean_cell(cell):
    return _BOLD_RE.sub("", cell).strip()


def _match_field(header_cell):
    normalized = _clean_cell(header_cell).lower()
    for field, aliases in _HEADER_ALIASES.items():
        if normalized in aliases or any(alias in normalized for alias in aliases):
            return field
    return None


def _split_row(line):
    return [_clean_cell(c) for c in line.strip().strip("|").split("|")]


def parse_markdown_table(text):
    """Parses a GitHub-flavored markdown table out of free-form model text
    into a list of {"workhead", "description", "grade", "expiryDate"} dicts.

    Falls back to positional column mapping (workhead, description, grade,
    expiryDate) if the header row doesn't contain recognizable column names.
    """
    lines = [line.strip() for line in text.splitlines() if line.strip().startswith("|")]
    lines = [line for line in lines if not _SEPARATOR_RE.match(line)]
    if not lines:
        return []

    header_cells = _split_row(lines[0])
    field_map = [_match_field(c) for c in header_cells]

    if not any(field_map):
        fallback = ["workhead", "description", "grade", "expiryDate"]
        field_map = [fallback[i] if i < len(fallback) else None for i in range(len(header_cells))]

    rows = []
    for line in lines[1:]:
        cells = _split_row(line)
        record = {}
        for idx, field in enumerate(field_map):
            if field and idx < len(cells):
                record[field] = cells[idx]
        if any(record.get(k) for k in ("workhead", "description", "grade", "expiryDate")):
            rows.append(
                {
                    "workhead": record.get("workhead") or "—",
                    "description": record.get("description") or "—",
                    "grade": record.get("grade") or "—",
                    "expiryDate": record.get("expiryDate") or "—",
                }
            )
    return rows


# Gemini's expiryDate free text isn't guaranteed to come back in one fixed
# format, so try the formats actually observed/likely (BCA's own DD/MM/YYYY
# is what it has echoed in practice) plus a few common variants.
_EXPIRY_FORMATS = (
    "%d/%m/%Y",
    "%d-%m-%Y",
    "%Y-%m-%d",
    "%d %b %Y",
    "%d %B %Y",
    "%b %d, %Y",
    "%B %d, %Y",
)


# Gemini sometimes appends an annotation despite the "without explanation"
# instruction (e.g. "1 July 2022 (Expired)"), which breaks a full-string
# format match. Extract just the date-looking substring first so trailing
# text like "(Expired)" doesn't make an otherwise-parseable date fail.
_DATE_SUBSTRING_RE = re.compile(
    r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}"
    r"|\d{4}-\d{1,2}-\d{1,2}"
    r"|\d{1,2}\s+[A-Za-z]+\s+\d{4}"
    r"|[A-Za-z]+\s+\d{1,2},?\s+\d{4}"
)


def _parse_expiry(expiry_str):
    """Parses a free-text expiry date. Returns None if it can't be parsed
    in any known format — treated as not-expired, since we can't prove a
    registration has lapsed from an unparseable date."""
    text = (expiry_str or "").strip()
    match = _DATE_SUBSTRING_RE.search(text)
    candidate = match.group(0) if match else text
    for fmt in _EXPIRY_FORMATS:
        try:
            return datetime.datetime.strptime(candidate, fmt).date()
        except ValueError:
            continue
    return None


# --- data.gov.sg dataset, used only as a background sanity check ----------

_DATASET_URL = "https://data.gov.sg/api/action/datastore_search"
_RESOURCE_ID = "d_dcda79be4aded5f9e769b8e23ff69b47"


def _dataset_workheads(uen):
    """Returns the set of workhead codes data.gov.sg's official dataset has
    on record for a UEN. Raises on failure — caller decides how to handle
    that (this is a best-effort sanity check, not the primary lookup)."""
    resp = requests.get(
        _DATASET_URL,
        params={"resource_id": _RESOURCE_ID, "filters": f'{{"uen_no":"{uen}"}}', "limit": 100},
        timeout=15,
    )
    resp.raise_for_status()
    records = resp.json()["result"]["records"]
    return {(r.get("workhead") or "").strip().upper() for r in records if r.get("workhead")}


def _sanity_check_against_dataset(uen, gemini_rows):
    """Best-effort background check: compares Gemini's workhead codes for a
    UEN against the official dataset's and logs a warning on disagreement,
    for manual review — never raises, never changes what's returned to the
    caller. Deliberately does NOT compare expiry dates: the dataset's
    expiry_date is known to lag the live BCA site by a registration cycle
    or more (see module docstring), so that comparison alone would just be
    noise, not a useful fabrication/omission signal."""
    try:
        gemini_workheads = {
            (row.get("workhead") or "").strip().upper() for row in gemini_rows if row.get("workhead")
        }
        dataset_workheads = _dataset_workheads(uen)
    except Exception:
        logger.exception("BCA sanity-check: failed to query dataset for UEN %s", uen)
        return

    if gemini_workheads and not dataset_workheads:
        logger.warning(
            "BCA sanity-check MISMATCH for UEN %s: Gemini returned workheads %s but the official "
            "data.gov.sg dataset has zero records for this UEN — possible fabrication, needs manual review.",
            uen,
            sorted(gemini_workheads),
        )
    elif dataset_workheads and not gemini_workheads:
        logger.warning(
            "BCA sanity-check MISMATCH for UEN %s: Gemini returned no workheads but the official "
            "dataset has %s on record — possible false negative, needs manual review.",
            uen,
            sorted(dataset_workheads),
        )
    elif gemini_workheads != dataset_workheads:
        logger.warning(
            "BCA sanity-check MISMATCH for UEN %s: workhead codes differ — Gemini=%s vs dataset=%s "
            "— needs manual review.",
            uen,
            sorted(gemini_workheads),
            sorted(dataset_workheads),
        )


def fetch_bca_workheads(uen):
    """Calls Gemini (Google Search grounded) to look up BCA-registered
    contractor workheads for a UEN — this is the primary, user-facing
    result. Also runs a background sanity check against BCA's official
    dataset (logs a warning on disagreement; never alters this return
    value).

    Returns a list of dicts (one per workhead row, since a company can hold
    multiple workhead registrations); an empty list if none were found.
    """
    client = get_client()
    grounding_tool = types.Tool(google_search=types.GoogleSearch())
    config = types.GenerateContentConfig(tools=[grounding_tool])

    prompt = (
        f"For UEN {uen}, check https://www.bca.gov.sg/ for what registered "
        f"contractors they have. Return a table of workhead, description, "
        f"grade, and expiry date (the registration/licence expiry date for "
        f"that workhead) without explanation."
    )

    response = client.models.generate_content(
        model=MODEL,
        contents=prompt,
        config=config,
    )

    text = response.text or ""
    try:
        rows = parse_markdown_table(text)
    except Exception:
        logger.exception("Failed to parse BCA table for UEN %s", uen)
        return []

    # Gemini sometimes returns a "no registrations found" sentence as the
    # table's only cell instead of an empty table (e.g. observed:
    # "*No registered contractors found*") — parse_markdown_table has no
    # way to tell that apart from a real row, so it comes back as a
    # single "workhead" row that isn't actually a workhead. Drop any row
    # whose workhead doesn't look like an actual BCA code (short
    # letters+digits, e.g. "CW01"/"ME05"/"FM03"), so a not-found sentence
    # is treated as "not found" everywhere downstream (sanity check,
    # expiry filter, and main.py's compliance check), not as a fabricated
    # registration.
    rows = [row for row in rows if _VALID_WORKHEAD_RE.match((row.get("workhead") or "").strip().upper())]

    # Sanity-check against the *full* set Gemini returned (fabrication
    # detection is about whether a registration exists at all, independent
    # of whether it's since expired) before filtering out expired rows.
    _sanity_check_against_dataset(uen, rows)

    today = datetime.date.today()
    visible_rows = []
    for row in rows:
        expiry_date = _parse_expiry(row.get("expiryDate"))

        # Per explicit user instruction: a row with neither a parseable
        # expiry date nor a resolvable tendering limit doesn't carry enough
        # information to pre-qualify on, so it's dropped entirely rather
        # than shown with "—" placeholders.
        if expiry_date is None and not has_tendering_limit(row.get("grade")):
            continue  # invalid entry — don't show

        if expiry_date is not None and expiry_date < today:
            continue  # expired — don't show, per pre-qualification rule
        # Normalize to DD/MM/YYYY for display, regardless of whatever
        # free-text format Gemini used (e.g. "1 July 2029" -> "01/07/2029").
        # Leave the raw text as-is if it couldn't be parsed, rather than
        # losing the (unparseable but possibly still useful) original.
        if expiry_date is not None:
            row["expiryDate"] = expiry_date.strftime("%d/%m/%Y")
        visible_rows.append(row)
    return visible_rows
