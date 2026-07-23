"""ATTOM owner-detail client — single-address lookup only.

Ported from mh-acquisitions's backend/attom_client.py, which additionally
had a batch wrapper (attom_fill_missing_owners) for filling gaps behind a
Regrid *radius* pull. This project only ever looks up one address at a
time (the building the user is currently viewing), so that batch wrapper
is dropped — fetch_owner_detail_guarded() below is its one-record
equivalent: budget-check, call, bump usage.

Request shape (address1/address2, apikey header) and the building-size
extraction (property[0].building.size.universalsize) were both validated
live against real ATTOM responses in the source project — see its
docs/DATA_SOURCES.md §B for the DE/MD/Philadelphia validation numbers.
"""
import logging
import os

import requests

from utils import get_with_retry
from database import bump_usage
from vendor_usage import check_budget, BudgetExceeded

logger = logging.getLogger(__name__)

ATTOM_API_KEY = os.environ.get("ATTOM_API_KEY", "")
ATTOM_ENABLED = bool(ATTOM_API_KEY)
ATTOM_DETAILOWNER_URL = "https://api.gateway.attomdata.com/propertyapi/v1.0.0/property/detailowner"


def fetch_owner_detail(address: str, city: str, state: str, zip_code: str) -> dict:
    """One ATTOM detailowner lookup. Caller is responsible for budget-guarding
    and bumping usage — see fetch_owner_detail_guarded() below. ATTOM bills
    per call regardless of whether it finds an owner."""
    if not ATTOM_ENABLED:
        raise RuntimeError("ATTOM_API_KEY not configured")

    address1 = address
    address2 = f"{city}, {state} {zip_code}".strip(", ")
    headers = {"apikey": ATTOM_API_KEY, "Accept": "application/json"}

    try:
        r = get_with_retry(
            ATTOM_DETAILOWNER_URL,
            params={"address1": address1, "address2": address2},
            headers=headers,
            timeout=30,
        )
    except requests.RequestException as exc:
        logger.warning("ATTOM detailowner request failed for %r: %s", address1, exc)
        return {"owner_name": None, "owner_name_missing_reason": f"ATTOM request failed: {exc}"[:200]}

    owner = None
    building_sqft = None
    if r.status_code == 200:
        body = r.json()
        try:
            owner = body["property"][0]["owner"]["owner1"]["fullname"]
        except (KeyError, IndexError, TypeError, ValueError):
            owner = None
        try:
            building_sqft = float(body["property"][0]["building"]["size"]["universalsize"])
        except (KeyError, IndexError, TypeError, ValueError):
            building_sqft = None

    result = {"building_sqft": building_sqft}
    if owner:
        result["owner_name"] = owner.strip()
        result["owner_name_missing_reason"] = None
    else:
        result["owner_name"] = None
        result["owner_name_missing_reason"] = "not published by ATTOM"
    return result


def fetch_owner_detail_guarded(db, address: str, city: str, state: str, zip_code: str) -> dict | None:
    """Budget-checked single lookup for the /lookup endpoint's ATTOM fallback.

    Returns None (no call made, no usage bumped) if the trial/plan budget
    doesn't have room — the caller should treat that the same as "ATTOM
    found nothing" rather than an error, per this project's established
    fill-gaps-only convention.
    """
    if not ATTOM_ENABLED:
        return None
    try:
        check_budget(db, "attom", 1)
    except BudgetExceeded:
        return None
    result = fetch_owner_detail(address, city, state, zip_code)
    bump_usage(db, "attom", 1)
    return result
