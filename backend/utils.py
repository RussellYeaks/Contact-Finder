"""Small shared HTTP/classification helpers.

Extracted from mh-acquisitions's backend/ingest.py (a 1,600-line file of
11 free county parcel connectors that are irrelevant here) — this project
only ever needed these three functions from it.
"""

import json
import logging
import os
import time

import requests

logger = logging.getLogger(__name__)

VALIDATION_ERRORS_PATH = os.path.join(os.path.dirname(__file__), "validation_errors.jsonl")


def append_validation_errors(errors: list[dict]) -> None:
    if not errors:
        return
    try:
        with open(VALIDATION_ERRORS_PATH, "a", encoding="utf-8") as f:
            for err in errors:
                f.write(json.dumps(err) + "\n")
    except OSError as exc:
        logger.error("Could not write validation errors to %s: %s", VALIDATION_ERRORS_PATH, exc)


RETRY_DELAYS = [2, 4, 8, 16, 32]   # seconds between attempts (5 max)
RETRY_STATUSES = {429, 503}


def get_with_retry(url: str, **kwargs) -> requests.Response:
    """requests.get with exponential back-off on 429/503/network errors.

    Up to 5 attempts with 2/4/8/16/32 s delays; logs URL, status, and attempt
    count before giving up.
    """
    last_exc: Exception | None = None
    for attempt, delay in enumerate(RETRY_DELAYS):
        try:
            resp = requests.get(url, **kwargs)
            if resp.status_code in RETRY_STATUSES:
                logger.warning(
                    "Rate-limited (attempt %d/%d): %s — HTTP %d, backing off %ds",
                    attempt + 1, len(RETRY_DELAYS), url, resp.status_code, delay,
                )
                if attempt < len(RETRY_DELAYS) - 1:
                    time.sleep(delay)
                continue
            return resp
        except requests.RequestException as exc:
            last_exc = exc
            logger.warning(
                "Request error (attempt %d/%d): %s — %s, backing off %ds",
                attempt + 1, len(RETRY_DELAYS), url, exc, delay,
            )
            if attempt < len(RETRY_DELAYS) - 1:
                time.sleep(delay)

    raise RuntimeError(
        f"All {len(RETRY_DELAYS)} attempts exhausted for {url}"
    ) from last_exc


def classify_owner_type(ownname: str | None) -> str:
    name = (ownname or "").upper()
    if not name:
        return ""
    if any(k in name for k in ("LLC", "L.L.C.")):
        return "llc"
    if any(k in name for k in (" LP", " L.P.", "LIMITED PARTNERSHIP", ", LP")):
        return "lp"
    if any(k in name for k in ("CORP", " INC", " CO ", " CO.", "CORPORATION", "COMPANY")):
        return "corporate"
    return "individual"
