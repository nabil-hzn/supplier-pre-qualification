"""Shared Gemini API client + model config, used by both the BCA workhead
lookup (bca_lookup.py) and the BizFile/ACRA entity lookup
(bizfile_lookup.py).
"""

import os

from google import genai

MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash")
_API_KEY = os.environ.get("GEMINI_API_KEY")

_client = None


def get_client():
    global _client
    if _client is None:
        if not _API_KEY:
            raise RuntimeError("GEMINI_API_KEY is not configured")
        _client = genai.Client(api_key=_API_KEY)
    return _client
