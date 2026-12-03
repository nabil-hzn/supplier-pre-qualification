"""
Cloud Function (2nd gen, HTTP trigger) that serves the UEN Lookup static
web app (index.html / style.css / script.js) and a JSON /lookup endpoint
that resolves:
  - Workhead / Description / Grade / Expiry Date live via Gemini + Google
    Search grounding against bca.gov.sg (bca_lookup.py, primary/displayed
    result), cross-checked in the background against BCA's official
    data.gov.sg dataset — a mismatch is logged for manual review, not
    auto-corrected (see bca_lookup.py's module docstring for why: neither
    source alone is fully trustworthy)
  - Entity Name / ACRA Status / Address live via Gemini + Google Search
    grounding against bizfile.gov.sg (bizfile_lookup.py)
  - BizSAFE Certification live from WSHC's status-check portal
    (bizsafe.wshc.sg, see _bizsafe_status_live below)
  - SGBC membership status live from the SGBC public member directory API
    (see _load_sgbc_status_map below)
  - Green 100 (SME Climate Pledge) status live from the GPRNT leaderboard
    API, matched by company name (see _load_green100_name_set below)
  - Tendering Limit from a static grade -> limit lookup table sourced from
    BCA's published tendering limits page (tendering_limits.py)
  - Compliance (Tick/Cross), one verdict per company (UEN), derived purely
    from other resolved company-level fields, no extra lookup (see
    _compliance_status below)

Entry point: uen_lookup_app
"""

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import functions_framework
import requests
from flask import Response

from bca_lookup import fetch_bca_workheads
from bizfile_lookup import fetch_bizfile_entity
from extract_pdf import ALLOWED_MODELS, DEFAULT_MODEL, MAX_PDF_BYTES, extract_rows
from extract_pdf import COLUMNS as EXTRACT_COLUMNS
from tendering_limits import tendering_limit_for_grade

logger = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))

# On the shared *.cloudfunctions.net domain, only paths under /<K_SERVICE>/*
# are routed to this function at all — a bare "/style.css" 503s before ever
# reaching this code. The direct *.run.app URL has no such prefix. index.html
# gets a <base href="/<K_SERVICE>/"> injected at serve time so relative asset
# links work on both, and _normalize_path strips that same prefix so it also
# resolves correctly when the *.run.app URL is loaded with the prefixed path.
_SERVICE_NAME = os.environ.get("K_SERVICE", "")

_STATIC_FILES = {
    "": ("index.html", "text/html; charset=utf-8"),
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/script.js": ("script.js", "application/javascript; charset=utf-8"),
    "/extract.js": ("extract.js", "application/javascript; charset=utf-8"),
    "/logo-white.png": ("logo-white.png", "image/png"),
    "/favicon-light.png": ("favicon-light.png", "image/png"),
    "/favicon-dark.png": ("favicon-dark.png", "image/png"),
}

_BINARY_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

# Cache static file contents in memory on cold start.
_STATIC_CACHE = {}


def _normalize_path(path):
    if _SERVICE_NAME and path.startswith(f"/{_SERVICE_NAME}"):
        path = path[len(_SERVICE_NAME) + 1 :] or "/"
    return path


def _index_html():
    if "index.html:rendered" not in _STATIC_CACHE:
        html = _load_static("index.html")
        if _SERVICE_NAME:
            html = html.replace(
                "</title>",
                f'</title>\n<base href="/{_SERVICE_NAME}/" />',
                1,
            )
        _STATIC_CACHE["index.html:rendered"] = html
    return _STATIC_CACHE["index.html:rendered"]

# Per-instance cache of Gemini/BCA lookups, so repeat searches on a warm
# instance don't re-spend a Gemini call. Not durable across cold starts.
_BCA_CACHE = {}

MAX_UENS_PER_REQUEST = 10

_DEFAULT_ENTITY_FIELDS = {
    "entityName": "N/A",
    "acraStatus": "N/A",
    "address": "N/A",
}

# Per-instance cache of BizFile/ACRA lookups, so repeat searches on a warm
# instance don't re-spend a Gemini call. Not durable across cold starts.
_BIZFILE_CACHE = {}

# SGBC (Singapore Green Building Council) public member directory. STATUS
# is read live per instance (cached after first load), same trade-off as
# the BizSAFE workbook above.
_SGBC_API_URL = "https://api.sgbc.online/memberships_v1/membership?action=getPublicMemberDirectory"
_SGBC_HEADERS = {
    "Authorization": "allow",
    "x-api-key": "SicgiMG19lagbR6Ugf6dy19f66tDAUoz9OlwVbju",
    "content-type": "application/json",
}
_SGBC_ITEMS_PER_PAGE = 1000

# Per-instance cache: UEN -> SGBC membershipStatus ("ACTIVE" / "EXPIRED" /
# etc). Populated once per cold start; not durable across cold starts, same
# trade-off as _BCA_CACHE. Guarded by a lock for the same reason.
_SGBC_STATUS_CACHE = None
_SGBC_LOCK = threading.Lock()

# Green 100 SME Climate Pledge leaderboard. Matched by company name (not
# UEN — the API has no UEN field), normalized by stripping everything but
# letters/digits so punctuation/spacing/case differences (e.g. "Pte. Ltd."
# vs "PTE LTD") don't cause false negatives.
_GREEN100_API_URL = "https://app.gprnt.ai/api/v1/cms/leaderboard"
_GREEN100_ITEMS_PER_PAGE = 1000
_GREEN100_COMPANY_TYPES = ("sme", "enterprise")

# Per-instance cache: set of normalized company names with an "Essential"
# pledge and type_of_company "sme". Same cold-start/locking trade-off as
# _SGBC_STATUS_CACHE.
_GREEN100_NAME_SET_CACHE = None
_GREEN100_LOCK = threading.Lock()


def _normalize_company_name(name):
    return re.sub(r"[^A-Z0-9]", "", (name or "").upper())


def _load_static(filename):
    if filename not in _STATIC_CACHE:
        path = os.path.join(_HERE, filename)
        if filename.endswith(_BINARY_EXTENSIONS):
            with open(path, "rb") as f:
                _STATIC_CACHE[filename] = f.read()
        else:
            with open(path, "r", encoding="utf-8") as f:
                _STATIC_CACHE[filename] = f.read()
    return _STATIC_CACHE[filename]


def _entity_fields(uen):
    """Returns {"entityName", "acraStatus", "address"} for a UEN, resolved
    live via Gemini + Google Search grounding against bizfile.gov.sg
    (bizfile_lookup.py). Any field the model didn't return falls back to
    "N/A" rather than failing the whole lookup."""
    if uen in _BIZFILE_CACHE:
        return _BIZFILE_CACHE[uen]

    try:
        fields = fetch_bizfile_entity(uen)
    except Exception:
        logger.exception("BizFile lookup failed for UEN %s", uen)
        fields = {}

    entity = {**_DEFAULT_ENTITY_FIELDS, **fields}
    _BIZFILE_CACHE[uen] = entity
    return entity


# Live BizSAFE status from WSHC's public status-check portal
# (https://bizsafe.wshc.sg/status-check). It's a Power Pages site; the page
# itself queries the anonymous Web API below with this same fetchXml, so we
# call it directly. Only bizSAFE Enterprise (category 900000000) records are
# used, same as the workbook's TYPE == 'E'.
_BIZSAFE_API_URL = "https://bizsafe.wshc.sg/_api/incidents"
_BIZSAFE_ENTERPRISE_CATEGORY = 900000000
_BIZSAFE_LIVE_TTL = 6 * 3600
_BIZSAFE_LIVE_CACHE = {}  # uen -> (fetched_at, status)
_BIZSAFE_FETCHXML = (
    '<fetch mapping="logical" no-lock="false" count="50" page="1">'
    '<entity name="incident">'
    '<attribute name="incidentid"/>'
    '<attribute name="ave_bizsafeappapplicationcategorycode"/>'
    '<attribute name="ave_bizsafeapplicationenterprisestatuscode"/>'
    '<attribute name="ave_bizsafeappexpirydate"/>'
    '<attribute name="ave_bizsafeapplevelcode"/>'
    '<filter type="and">'
    '<condition attribute="ave_bizsafepplicationstatuscode" operator="ne" value="900000000"/>'
    '<condition attribute="ave_bizsafeappapplicationcategorycode" operator="ne" value="900000002"/>'
    '<condition attribute="ave_bizsafepplicationstatuscode" operator="not-null"/>'
    '<condition attribute="ave_bizsafeapplicationenterprisestatuscode" operator="not-in">'
    '<value>900000000</value><value>900000008</value><value>900000009</value>'
    '<value>900000010</value><value>900000011</value></condition>'
    '<condition attribute="ave_bizsafeapplicationenterprisestatuscode" operator="not-null"/>'
    '</filter>'
    '<link-entity name="account" link-type="inner" from="accountid" to="ave_bizsafeappcompanyguid">'
    '<filter type="and"><condition attribute="ave_accountuentext" operator="eq" value="{uen}"/></filter>'
    '</link-entity></entity></fetch>'
)
_FV = "@OData.Community.Display.V1.FormattedValue"


def _bizsafe_status_live(uen):
    """Returns the latest bizSAFE Enterprise status ("Approved", "Expired",
    "Terminated", ...) for a UEN from the live WSHC portal, or "N/A" if the
    company has no enterprise record. Raises on network/API errors."""
    cached = _BIZSAFE_LIVE_CACHE.get(uen)
    if cached and time.time() - cached[0] < _BIZSAFE_LIVE_TTL:
        return cached[1]

    safe_uen = re.sub(r"[^A-Z0-9]", "", uen.upper())
    resp = requests.get(
        _BIZSAFE_API_URL,
        params={"fetchXml": _BIZSAFE_FETCHXML.replace("{uen}", safe_uen)},
        headers={
            "Accept": "application/json",
            "Prefer": 'odata.include-annotations="*"',
            "User-Agent": "Mozilla/5.0 (supplier-pre-qualification)",
        },
        timeout=20,
    )
    resp.raise_for_status()
    rows = [
        r for r in resp.json().get("value", [])
        if r.get("ave_bizsafeappapplicationcategorycode") == _BIZSAFE_ENTERPRISE_CATEGORY
    ]
    if not rows:
        status = "N/A"
    else:
        latest = max(rows, key=lambda r: r.get("ave_bizsafeappexpirydate") or "")
        status = latest.get("ave_bizsafeapplicationenterprisestatuscode" + _FV) or "N/A"
    _BIZSAFE_LIVE_CACHE[uen] = (time.time(), status)
    return status


def _bizsafe_status(uen):
    try:
        return _bizsafe_status_live(uen)
    except Exception:
        logger.exception("Live BizSAFE status-check failed for UEN %s", uen)
        return "Error"


def _load_sgbc_status_map():
    """Fetches the SGBC public member directory (paginated) and returns a
    UEN -> membershipStatus map."""
    global _SGBC_STATUS_CACHE
    if _SGBC_STATUS_CACHE is not None:
        return _SGBC_STATUS_CACHE

    with _SGBC_LOCK:
        if _SGBC_STATUS_CACHE is not None:
            return _SGBC_STATUS_CACHE

        all_records = []
        page = 1
        while True:
            body = {"itemsPerPage": _SGBC_ITEMS_PER_PAGE, "page": page}
            resp = requests.post(_SGBC_API_URL, headers=_SGBC_HEADERS, json=body, timeout=30)
            resp.raise_for_status()
            result = resp.json()

            all_records.extend(result["data"])

            if page >= result["totalNoOfPages"]:
                break
            page += 1

        status_map = {}
        for record in all_records:
            uen = str(record.get("uen") or "").strip().upper()
            if uen:
                status_map[uen] = record.get("membershipStatus", "N/A")

        _SGBC_STATUS_CACHE = status_map
        return _SGBC_STATUS_CACHE


def _sgbc_status(uen):
    """Returns "Yes" if the UEN is an ACTIVE SGBC member, "No" otherwise
    (not a member, membership lapsed/expired, or the directory failed to
    load)."""
    try:
        status = _load_sgbc_status_map().get(uen, "")
    except Exception:
        logger.exception("Failed to load SGBC membership directory")
        status = ""
    return "Yes" if status.strip().upper() == "ACTIVE" else "No"


def _load_green100_name_set():
    """Fetches the Green 100 SME Climate Pledge leaderboard (both "sme" and
    "enterprise" listings, each paginated) and returns the set of
    normalized company names with pledge_status "Essential" and
    type_of_company "sme"."""
    global _GREEN100_NAME_SET_CACHE
    if _GREEN100_NAME_SET_CACHE is not None:
        return _GREEN100_NAME_SET_CACHE

    with _GREEN100_LOCK:
        if _GREEN100_NAME_SET_CACHE is not None:
            return _GREEN100_NAME_SET_CACHE

        all_records = []
        for company_type in _GREEN100_COMPANY_TYPES:
            page = 1
            while True:
                resp = requests.get(
                    _GREEN100_API_URL,
                    params={"type": company_type, "limit": _GREEN100_ITEMS_PER_PAGE, "page": page},
                    timeout=30,
                )
                resp.raise_for_status()
                result = resp.json()

                all_records.extend(result["data"])

                if page >= result["pagination"]["totalPages"]:
                    break
                page += 1

        name_set = {
            _normalize_company_name(r.get("company_name"))
            for r in all_records
            if r.get("pledge_status") == "Essential" and r.get("type_of_company") == "sme"
        }
        name_set.discard("")

        _GREEN100_NAME_SET_CACHE = name_set
        return _GREEN100_NAME_SET_CACHE


def _green100_status(entity_name):
    """Returns "Yes" if entity_name matches (punctuation/case-insensitive)
    a company on the Green 100 Essential/SME leaderboard, "No" otherwise
    (including if the leaderboard fails to load)."""
    try:
        name_set = _load_green100_name_set()
    except Exception:
        logger.exception("Failed to load Green 100 leaderboard")
        return "No"
    return "Yes" if _normalize_company_name(entity_name) in name_set else "No"


# Company-level fields checked for the Compliance column (one verdict per
# UEN, not per workhead — grade/tendering limit/expiry date deliberately
# excluded since those vary per workhead within the same company). SGBC /
# Green 100 are also excluded — voluntary memberships, not mandatory
# criteria, so a "No"/blank value there shouldn't fail the company.
_COMPLIANCE_BAD_VALUES = {"", "—", "N/A", "NA", "UNAVAILABLE", "ERROR"}


def _compliance_status(entity_name, bizsafe, acra_status, address, has_bca_registration):
    """Returns "Tick" if the company has at least one BCA workhead
    registration and entityName/bizsafe/acraStatus/address are all
    resolved, "Cross" otherwise (no registration, or any of those is
    blank/"—"/N/A/Unavailable/Error)."""
    if not has_bca_registration:
        return "Cross"
    for value in (entity_name, bizsafe, acra_status, address):
        if str(value).strip().upper() in _COMPLIANCE_BAD_VALUES:
            return "Cross"
    return "Tick"


def _lookup_one_uen(uen):
    """Returns a list of result rows (one per BCA workhead) for a single UEN."""
    if uen in _BCA_CACHE:
        workheads = _BCA_CACHE[uen]
    else:
        workheads = fetch_bca_workheads(uen)
        # Gemini's grounded BCA search is known to be non-deterministic
        # (documented false negatives/positives across sessions) — only
        # cache a successful (non-empty) lookup. Caching an empty result
        # would make one unlucky call's "no registration found" sticky for
        # every subsequent search of this UEN on the same warm instance,
        # instead of giving each search a fresh chance to find the real
        # registration.
        if workheads:
            _BCA_CACHE[uen] = workheads

    entity = _entity_fields(uen)
    bizsafe = _bizsafe_status(uen)
    sgbc = _sgbc_status(uen)
    green100 = _green100_status(entity["entityName"])
    compliance = _compliance_status(
        entity["entityName"], bizsafe, entity["acraStatus"], entity["address"], has_bca_registration=bool(workheads)
    )

    if not workheads:
        return [
            {
                "uen": uen,
                "entityName": entity["entityName"],
                "workhead": "—",
                "description": "No BCA registration found",
                "grade": "—",
                "tenderingLimit": "—",
                "expiryDate": "—",
                "bizsafe": bizsafe,
                "acraStatus": entity["acraStatus"],
                "sgbc": sgbc,
                "green100": green100,
                "address": entity["address"],
                "compliance": compliance,
                "found": False,
            }
        ]

    return [
        {
            "uen": uen,
            "entityName": entity["entityName"],
            "workhead": w["workhead"],
            "description": w["description"],
            "grade": w["grade"],
            "tenderingLimit": tendering_limit_for_grade(w["grade"]),
            "expiryDate": w["expiryDate"],
            "bizsafe": bizsafe,
            "acraStatus": entity["acraStatus"],
            "sgbc": sgbc,
            "green100": green100,
            "address": entity["address"],
            "compliance": compliance,
            "found": True,
        }
        for w in workheads
    ]


def _error_rows(uen, message):
    return [
        {
            "uen": uen,
            "entityName": "Error",
            "workhead": "—",
            "description": message,
            "grade": "—",
            "tenderingLimit": "—",
            "expiryDate": "—",
            "bizsafe": "—",
            "acraStatus": "—",
            "sgbc": "—",
            "green100": "—",
            "address": "—",
            "compliance": "Cross",
            "found": False,
        }
    ]


def _handle_lookup(request):
    try:
        payload = request.get_json(force=True, silent=True) or {}
    except Exception:
        payload = {}

    raw_uens = payload.get("uens") or []
    uens = [str(u).strip().upper() for u in raw_uens if str(u).strip()]

    seen = set()
    unique_uens = []
    for u in uens:
        if u not in seen:
            seen.add(u)
            unique_uens.append(u)

    if not unique_uens:
        return Response(
            json.dumps({"error": "No UENs provided"}),
            status=400,
            mimetype="application/json",
        )

    if len(unique_uens) > MAX_UENS_PER_REQUEST:
        return Response(
            json.dumps(
                {"error": f"Too many UENs in one request (max {MAX_UENS_PER_REQUEST})"}
            ),
            status=400,
            mimetype="application/json",
        )

    by_uen = {}
    with ThreadPoolExecutor(max_workers=min(5, len(unique_uens))) as pool:
        futures = {pool.submit(_lookup_one_uen, uen): uen for uen in unique_uens}
        for fut in as_completed(futures):
            uen = futures[fut]
            try:
                by_uen[uen] = fut.result()
            except Exception:
                logger.exception("Lookup failed for UEN %s", uen)
                by_uen[uen] = _error_rows(uen, "Lookup failed — please try again")

    results = []
    for uen in unique_uens:  # preserve the order the user typed them in
        results.extend(by_uen[uen])

    return Response(json.dumps({"results": results}), status=200, mimetype="application/json")


def _json_response(obj, status=200):
    return Response(json.dumps(obj), status=status, mimetype="application/json")


def _handle_extract_pdf(request):
    """POST multipart: file=<pdf>, model=<gemini model id>, type=<optional
    Type of Equipment override>. Returns {"rows": [...], "columns": [...],
    "meta": {...}} in the R&M cost-database template (see extract_pdf.py)."""
    f = request.files.get("file")
    if f is None:
        return _json_response({"error": "No PDF uploaded"}, 400)
    data = f.read()
    if not data.startswith(b"%PDF"):
        return _json_response({"error": f"{f.filename} is not a PDF"}, 400)
    if len(data) > MAX_PDF_BYTES:
        return _json_response({"error": f"{f.filename} is larger than 20 MB"}, 400)

    model = (request.form.get("model") or DEFAULT_MODEL).strip()
    if model not in ALLOWED_MODELS:
        return _json_response({"error": f"Unsupported model: {model}"}, 400)
    type_hint = (request.form.get("type") or "").strip()[:40]

    try:
        rows, meta = extract_rows(data, model=model, type_hint=type_hint)
    except Exception as exc:
        logger.exception("PDF extraction failed for %s", f.filename)
        return _json_response({"error": f"Extraction failed: {exc}"}, 502)

    meta["file"] = f.filename
    return _json_response({"rows": rows, "columns": EXTRACT_COLUMNS, "meta": meta})


@functions_framework.http
def uen_lookup_app(request):
    path = _normalize_path(request.path or "/")

    if path == "/lookup" and request.method == "POST":
        return _handle_lookup(request)

    if path == "/extract-pdf" and request.method == "POST":
        return _handle_extract_pdf(request)

    entry = _STATIC_FILES.get(path)
    if entry is None:
        return Response("Not found", status=404, mimetype="text/plain")

    filename, mimetype = entry
    try:
        body = _index_html() if filename == "index.html" else _load_static(filename)
    except FileNotFoundError:
        return Response("Not found", status=404, mimetype="text/plain")

    resp = Response(body, status=200, content_type=mimetype)
    resp.headers["Cache-Control"] = "public, max-age=300"
    return resp
