"""Contract PDF -> R&M cost-database rows, via Gemini (native PDF input).

Used by main.py's POST /extract-pdf. Returns rows in the same 14-column
template as the GP_MPPL R&M Costs database (Year, Validity, Site, Type of
Equipment, ... Remarks), focused on the contract's "Contract Price and
Schedule of Rates" annex.

Model choice was benchmarked 2026-11-02 on two real contracts (Schneider BMS,
DeltaFrontier FRS): gemini-3.5-flash and gemini-3.1-pro-preview both scored
100% on every price; Flash was ~2x faster. A response schema is enforced so
the keys can't drift (an unconstrained Flash run once returned
"Subcategory_of_Equipment" for one row).
"""

import json
import time

from google.genai import types

from gemini_client import get_client

ALLOWED_MODELS = {
    "gemini-3.5-flash": "Gemini 3.5 Flash",
    "gemini-3.1-pro-preview": "Gemini 3.1 Pro",
}
DEFAULT_MODEL = "gemini-3.5-flash"
MAX_PDF_BYTES = 20 * 1024 * 1024  # Gemini inline-data limit

# JSON key -> template column header (order = table column order)
COLUMNS = [
    ("year", "Year"),
    ("validity", "Validity"),
    ("site", "Site"),
    ("typeOfEquipment", "Type of Equipment"),
    ("subcategory", "Subcategory of Equipment"),
    ("classification", "Equipment Classification"),
    ("category", "Category"),
    ("unitRate", "Unit Rate"),
    ("uom", "UOM"),
    ("perSqft", "$/sqft"),
    ("frequency", "Frequency"),
    ("qty", "QTY"),
    ("supplier", "Appointed Supplier"),
    ("remarks", "Remarks"),
]

_SCHEMA = types.Schema(
    type=types.Type.ARRAY,
    items=types.Schema(
        type=types.Type.OBJECT,
        properties={
            k: types.Schema(type=types.Type.NUMBER if k == "unitRate" else types.Type.STRING)
            for k, _ in COLUMNS
        },
        required=[k for k, _ in COLUMNS],
        property_ordering=[k for k, _ in COLUMNS],
    ),
)

_PROMPT = """You are extracting repair & maintenance cost data from a service/maintenance contract PDF for a property cost database.
Focus on the annex/schedule titled like "CONTRACT PRICE AND SCHEDULE OF RATES" (contract price breakdown, discounts, schedule of rates for parts/hardware/software, manpower/labour rates, miscellaneous, cable works). Ignore general legal clauses.

Return a JSON array; each element is one table row with these keys:
year, validity, site, typeOfEquipment, subcategory, classification, category, unitRate, uom, perSqft, frequency, qty, supplier, remarks

General rules:
- unitRate is a plain number in S$ (no $ or commas). Copy every rate exactly as printed; only compute when a per-service rate must be derived (round to 2 decimals).
- site: short building code. Millenia Tower = "MT", Centennial Tower = "CT". For other buildings use a short uppercase abbreviation of the building name. If a rate applies to several sites, join codes with "/" (e.g. "MT/CT").
- typeOfEquipment: one short system code used for EVERY row (e.g. BMS, FRS, ACMV, LIFT, FIRE, CCTV).{type_hint}
- supplier: short contractor name (e.g. "Schneider", "DeltaFrontier"), same on every row.
- category: "OPEX" unless the document clearly describes capital/upgrade works.
- perSqft: "" unless the document gives a $/sqft figure.

Base contract price rows:
- One row per contract year (and per site if the price is broken down by site).
- unitRate = amount per service (e.g. per monthly / per quarterly servicing). If only an annual amount is given, divide by the number of services per year.
- If both a discounted and a non-discounted price are given, use the DISCOUNTED (payable) price for unitRate and state the non-discounted amount and discount condition in remarks.
- year = calendar year in which that contract year starts. validity = whole contract term "YYYY-YYYY".
- subcategory and classification = same value as typeOfEquipment. uom = "per monthly servicing" / "per quarterly servicing" etc. frequency = Monthly / Quarterly / etc. qty = "1 LOT".
- remarks: exact period of coverage, number of services, annual amount, comprehensive vs non-comprehensive, discount info.

Schedule of Rates rows (parts, hardware, software, labour, misc, cable works):
- One row per item; each labour time band (office hours / after hours / Sun & PH, per hour / per man-day) is its own row.
- year = start year of the SOR validity (or contract start if not stated); validity = SOR validity "YYYY-YYYY" (or contract term).
- subcategory = section/type (e.g. Controller, Sensor, Valve, Actuator, Hardware, Software, Manpower, Labour, Miscellaneous, Cable Works).
- classification = item name + short description. uom = the unit in the document (Each, Lot, manday, Per Hour, Per Metre, Year...). frequency = "As required". qty = "1".
- remarks: S/No, model number, and conditions (minimum hours, inclusions/exclusions).

Example rows from the existing database (format reference only):
year=2026 | validity=2026-2027 | site=CT | typeOfEquipment=BMS | subcategory=BMS | classification=BMS | category=OPEX | unitRate=3675.67 | uom=per monthly servicing | perSqft= | frequency=Monthly | qty=1 LOT | supplier=Schneider | remarks=Base contract with 9.5% discount; S$44,108/yr
year=2026 | validity=2026-2027 | site=CT | typeOfEquipment=BMS | subcategory=Controller | classification=Automation Server Premium | category=OPEX | unitRate=4180 | uom=Each | perSqft= | frequency=As required | qty=1 | supplier=Schneider | remarks=S/No 1; Model SXWASPXXX10001
"""


def extract_rows(pdf_bytes, model=DEFAULT_MODEL, type_hint=""):
    """Returns (rows, meta). rows = list of dicts keyed by COLUMNS json keys."""
    if model not in ALLOWED_MODELS:
        raise ValueError(f"Unsupported model: {model}")
    hint = ""
    if type_hint:
        hint = f' The user specified typeOfEquipment = "{type_hint}"; use exactly that.'
    prompt = _PROMPT.replace("{type_hint}", hint)

    started = time.time()
    resp = get_client().models.generate_content(
        model=model,
        contents=[types.Part.from_bytes(data=pdf_bytes, mime_type="application/pdf"), prompt],
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=_SCHEMA,
            temperature=0,
        ),
    )
    seconds = round(time.time() - started, 1)

    rows = json.loads(resp.text or "[]")
    if isinstance(rows, dict):
        rows = next((v for v in rows.values() if isinstance(v, list)), [])
    clean = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        row = {k: ("" if r.get(k) is None else r.get(k)) for k, _ in COLUMNS}
        if type_hint:
            row["typeOfEquipment"] = type_hint
        clean.append(row)

    usage = getattr(resp, "usage_metadata", None)
    meta = {
        "model": model,
        "modelLabel": ALLOWED_MODELS[model],
        "seconds": seconds,
        "outputTokens": getattr(usage, "candidates_token_count", None),
    }
    return clean, meta
