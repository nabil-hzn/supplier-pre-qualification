"""
Looks up a company's ACRA/BizFile entity name, entity status, and
registered address via the Gemini API with Google Search grounding.

Ported from the standalone notebook script that iterated a DataFrame of
UENs, called Gemini with a google_search grounding tool against
bizfile.gov.sg, and parsed "Field: value" bullet lines out of the response
text. Unlike the notebook original (which assumed the bullets always come
back in a fixed order and renamed rows 1/2 positionally), fields here are
matched by their label so a differently-ordered or partial response still
parses correctly.
"""

import logging
import re

from google.genai import types

from gemini_client import MODEL, get_client

logger = logging.getLogger(__name__)

_BOLD_RE = re.compile(r"\*\*")
_BULLET_RE = re.compile(r"^[*\-]\s*")

_FIELD_ALIASES = {
    "entityName": {"entity name", "company name", "name"},
    "acraStatus": {"entity status", "status", "company status", "acra status"},
    "address": {"address", "registered address", "bca registered address"},
}


def _clean(text):
    return _BOLD_RE.sub("", text).strip()


def _match_field(label):
    normalized = _clean(label).lower()
    for field, aliases in _FIELD_ALIASES.items():
        if normalized in aliases or any(alias in normalized for alias in aliases):
            return field
    return None


def _normalize_status(status):
    """Maps free-form status text onto the vocabulary the frontend badge
    already understands ("Live" -> green, anything else -> red/struck)."""
    normalized = status.lower()
    if "live" in normalized:
        return "Live"
    if "struck" in normalized:
        return "Struck Off"
    return status


def parse_bizfile_fields(text):
    """Parses "Field: value" bullet lines out of free-form model text into
    a {"entityName", "acraStatus", "address"} dict. Missing fields are
    simply absent from the result, letting the caller fall back."""
    result = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or not _BULLET_RE.match(line):
            continue
        line = _clean(_BULLET_RE.sub("", line))
        label, sep, value = line.partition(":")
        if not sep:
            continue
        field = _match_field(label)
        value = value.strip()
        if field and value:
            result[field] = value.title()

    if "acraStatus" in result:
        result["acraStatus"] = _normalize_status(result["acraStatus"])

    return result


def fetch_bizfile_entity(uen):
    """Calls Gemini (Google Search grounded) to look up a UEN's ACRA entity
    name, entity status, and registered address from bizfile.gov.sg.

    Returns a {"entityName", "acraStatus", "address"} dict; fields the
    model didn't return are simply omitted, not an empty dict overall,
    so the caller can fall back per-field.
    """
    client = get_client()
    grounding_tool = types.Tool(google_search=types.GoogleSearch())
    config = types.GenerateContentConfig(tools=[grounding_tool])

    prompt = (
        f"UEN: {uen}, please check https://www.bizfile.gov.sg/ (ACRA) for "
        f"the entity name, entity status and registered address. Answer as "
        f"bullet points, one field per line, formatted exactly as "
        f"'Entity Name: ...', 'Entity Status: ...', 'Address: ...', with no "
        f"other text."
    )

    response = client.models.generate_content(
        model=MODEL,
        contents=prompt,
        config=config,
    )

    text = response.text or ""
    try:
        return parse_bizfile_fields(text)
    except Exception:
        logger.exception("Failed to parse BizFile fields for UEN %s", uen)
        return {}
