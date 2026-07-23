"""On-demand Regrid parcel lookup, scoped to exactly one address.

Ported and substantially rewritten from mh-acquisitions's
backend/regrid_client.py, which pulled every parcel within a user-drawn
map *radius* — appropriate for a full-county sourcing tool, but expensive
for no reason here: Regrid has no server-side attribute filter at all
(confirmed against its real API docs and a live 400 error in the source
project — see its docs/DATA_SOURCES.md §B), so a radius sweep always costs
the same regardless of what's actually wanted out of it.

This project only ever needs ONE parcel — the building the user is already
looking at in CoStar — so there's no sweep to filter in the first place.
fetch_single_parcel() geocodes the address, then makes one Regrid call with
limit=1 and a radius just wide enough to catch that one parcel. Same
validation/field-mapping as the source project, dropped everything about
pagination, hit_cap, and REGRID_MAX_PARCELS_PER_PULL — none of it applies
to a single-point lookup.
"""
import logging
import os
import re

from pydantic import BaseModel, ValidationError, field_validator

from utils import get_with_retry, classify_owner_type
from database import bump_usage
from geocode import geocode_address
from vendor_usage import check_budget, BudgetExceeded

logger = logging.getLogger(__name__)

REGRID_API_KEY = os.environ.get("REGRID_API_KEY", "")
REGRID_ENABLED = bool(REGRID_API_KEY)

REGRID_PARCEL_URL = "https://app.regrid.com/api/v2/parcels/query"
# Tight enough to catch just the one parcel at a geocoded point, wide enough
# to tolerate Nominatim's geocoding not landing exactly on the parcel centroid.
_LOOKUP_RADIUS_METERS = 15

_US_STATE_CODES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL",
    "IN", "IA", "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT",
    "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI",
    "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY", "DC",
}


class _RegridParcel(BaseModel):
    """Owner/mailing/sqft are optional — Regrid can legitimately omit them,
    which is exactly what triggers the ATTOM fallback (attom_client.py)."""

    address: str
    city: str
    state: str
    zip_code: str
    latitude: float
    longitude: float
    owner_name: str | None = None
    owner_mailing_address: str | None = None
    building_sqft: float | None = None

    @field_validator("address")
    @classmethod
    def _address_non_empty(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("must not be empty")
        return v

    @field_validator("state")
    @classmethod
    def _state_is_valid(cls, v: str) -> str:
        if v not in _US_STATE_CODES:
            raise ValueError(f"unrecognized state code {v!r}")
        return v

    @field_validator("zip_code")
    @classmethod
    def _zip_is_5_digits(cls, v: str) -> str:
        if not re.fullmatch(r"\d{5}", v):
            raise ValueError(f"zip_code must be 5 digits, got {v!r}")
        return v


def _geojson_centroid(geometry: dict | None) -> tuple[float | None, float | None]:
    """Regrid's parcel geometry is usually a Polygon/MultiPolygon boundary,
    not a bare point — average the exterior ring's vertices rather than
    assuming `coordinates` is a flat [lng, lat] pair."""
    if not geometry:
        return None, None
    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if not coords:
        return None, None

    if gtype == "Point":
        lng, lat = coords[0], coords[1]
        return float(lat), float(lng)

    if gtype == "Polygon":
        ring = coords[0]
    elif gtype == "MultiPolygon":
        ring = coords[0][0]
    else:
        return None, None

    if not ring:
        return None, None
    lngs = [pt[0] for pt in ring]
    lats = [pt[1] for pt in ring]
    return sum(lats) / len(lats), sum(lngs) / len(lngs)


def _bucket_property_type(land_use: str | None) -> str:
    lu = (land_use or "").strip().lower()
    if any(kw in lu for kw in ("industrial", "warehouse", "distribution", "manufactur")):
        return "warehouse"
    return "office"


def fetch_single_parcel(db, address: str, city: str, state: str, zip_code: str) -> dict | None:
    """Geocode the address, then one Regrid /parcels/query call (limit=1,
    ~15m radius) to fetch just that one parcel.

    Returns None — never raises for a "no result" case — if geocoding
    fails, Regrid returns nothing, or the persistent Regrid budget guard
    doesn't have room. The caller (main.py) treats None the same as "no
    match" and falls back to ATTOM. Raises RuntimeError only on an actual
    Regrid API error (bad token, HTTP failure) so that's still surfaced
    distinctly from a plain no-match.
    """
    if not REGRID_ENABLED:
        return None

    geocoded = geocode_address(address, city, state, zip_code)
    if geocoded is None:
        logger.warning("Could not geocode %r, %r, %r %r — skipping Regrid lookup", address, city, state, zip_code)
        return None
    lat, lng = geocoded

    try:
        check_budget(db, "regrid", 1)
    except BudgetExceeded:
        return None

    params = {
        "token": REGRID_API_KEY,
        "lat": lat,
        "lon": lng,
        "radius": _LOOKUP_RADIUS_METERS,
        "limit": 1,
    }
    r = get_with_retry(REGRID_PARCEL_URL, params=params, timeout=30)
    if not r.ok:
        # Never let the token-bearing request URL leak into a raised message
        # (requests' default HTTPError text includes the full URL, query
        # string and all) — it would surface in API error responses.
        raise RuntimeError(f"Regrid API returned HTTP {r.status_code}: {r.text[:300]}")
    data = r.json()
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"Regrid API error: {data['error']}")
    features = data.get("parcels", {}).get("features", []) if isinstance(data, dict) else []

    # Regrid bills per parcel record returned, hit or miss — bump before
    # any validation, since the charge already happened regardless of
    # whether the record turns out usable.
    if features:
        bump_usage(db, "regrid", len(features))
    if not features:
        return None

    feat = features[0]
    props = feat.get("properties", {}) if isinstance(feat, dict) else {}
    fields = props.get("fields", {})
    lat_raw, lng_raw = _geojson_centroid(feat.get("geometry"))

    addr = " ".join((fields.get("address") or address).split())
    resolved_city = (fields.get("scity") or fields.get("city") or city).strip().title()
    resolved_state = (fields.get("state2") or state).strip().upper()
    resolved_zip = (fields.get("szip5") or fields.get("zip") or zip_code).strip()[:5]
    owner = (fields.get("owner") or "").strip() or None
    mail_addr = ", ".join(filter(None, [
        (fields.get("mailadd") or "").strip().title(),
        f"{(fields.get('mail_city') or '').strip().title()}, "
        f"{(fields.get('mail_state2') or '').strip().upper()} "
        f"{(fields.get('mail_zip') or '').strip()[:5]}".strip(", "),
    ])) or None
    sqft = fields.get("area_building") or fields.get("recrdareano")
    try:
        sqft = float(sqft) if sqft else None
    except (TypeError, ValueError):
        sqft = None

    # Field name isn't confirmed against a live Regrid response (varies by
    # county/state, same caveat the owner-name field already lives with) —
    # try the commonly-seen keys and fall back to None rather than guess.
    last_sale_date = (
        fields.get("saledate") or fields.get("lastsaledate") or fields.get("lastsaledate2")
    )
    last_sale_date = str(last_sale_date).strip()[:10] if last_sale_date else None

    try:
        validated = _RegridParcel(
            address=addr,
            city=resolved_city,
            state=resolved_state,
            zip_code=resolved_zip,
            latitude=float(lat_raw) if lat_raw is not None else float("nan"),
            longitude=float(lng_raw) if lng_raw is not None else float("nan"),
            owner_name=owner,
            owner_mailing_address=mail_addr,
            building_sqft=sqft,
        )
    except (ValidationError, TypeError, ValueError) as exc:
        logger.warning("Regrid parcel for %r failed validation: %s", addr, exc)
        return None

    mail_state = (fields.get("mail_state2") or "").strip().upper()
    is_absentee = bool(mail_state and mail_state != validated.state)

    return {
        "address": validated.address,
        "city": validated.city,
        "state": validated.state,
        "zip_code": validated.zip_code,
        "property_type": _bucket_property_type(fields.get("usedesc") or fields.get("zoning_description")),
        "owner_name": validated.owner_name,
        "owner_type": classify_owner_type(validated.owner_name) if validated.owner_name else None,
        "owner_mailing_address": validated.owner_mailing_address,
        "is_absentee": is_absentee,
        "building_sqft": validated.building_sqft,
        "last_sale_date": last_sale_date,
    }
