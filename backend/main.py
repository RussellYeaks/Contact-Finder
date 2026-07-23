"""FastAPI backend for the CoStar contact-gap Chrome extension.

One real endpoint: POST /lookup. Given an address (and optionally the
owner name/type CoStar already shows on screen), returns whatever owner
and contact info can be resolved:

  1. If a known owner name was supplied, skip owner discovery entirely —
     CoStar already told us.
  2. Otherwise: one single-point Regrid lookup (regrid_client.fetch_single_parcel),
     falling back to one ATTOM call (attom_client.fetch_owner_detail_guarded)
     if Regrid found no owner and its own budget allows.
  3. Once an owner is known, classify it and — if it's an LLC/LP/corporate —
     run the registry/OpenCorporates/OpenSOSData waterfall (enrich.enrich_owner)
     to resolve it to a real person.
  4. Build a ready-to-copy ZoomInfo prompt for whatever's still missing,
     adapted from the source project's PropertyDetail.tsx template (minus
     the "property #{id}" framing — nothing persists here to reference).

No property/contact table at all — this tool has no pipeline to persist
across requests, only the Regrid/ATTOM spend guard in database.py needs
to survive a restart. See database.py's and enrich.py's module docstrings
for the full reasoning.
"""
import logging
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy.orm import Session

import attom_client
import regrid_client
from database import SessionLocal, init_db
from enrich import enrich_owner
from utils import classify_owner_type
from vendor_usage import usage_summary

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = FastAPI(title="CoStar Contact Finder")

# Chrome extension popups call from a chrome-extension://<id> origin — allow
# any origin for local dev; tighten to the extension's actual ID once known
# (chrome-extension://<your-extension-id>) before this goes beyond localhost.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

init_db()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class LookupRequest(BaseModel):
    address: str
    city: str
    state: str
    zip_code: str
    known_owner_name: Optional[str] = None
    known_owner_type: Optional[str] = None


class LookupResponse(BaseModel):
    address: str
    city: str
    state: str
    zip_code: str
    owner_name: Optional[str] = None
    owner_type: Optional[str] = None
    owner_source: Optional[str] = None  # "costar" | "regrid" | "attom" | None
    building_sqft: Optional[float] = None
    registered_agent: Optional[str] = None
    managing_member: Optional[str] = None
    phone: Optional[str] = None
    phone_missing_reason: Optional[str] = None
    email: Optional[str] = None
    email_missing_reason: Optional[str] = None
    contact_form_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    registry_lookup_status: Optional[str] = None
    contact_source: Optional[str] = None
    zoominfo_prompt: str


def _build_zoominfo_prompt(
    address: str, city: str, state: str,
    owner_name: Optional[str], owner_type: Optional[str], known_contact: Optional[str],
) -> str:
    owner_clause = f'"{owner_name or "unknown"}" (type: {owner_type or "unknown"})'
    resolved_clause = f', resolved contact: "{known_contact}"' if known_contact else ""
    return (
        f"Look up ZoomInfo contact info (phone, email, LinkedIn) for the owner of "
        f"{address}, {city}, {state}. Owner on record: {owner_clause}{resolved_clause}. "
        f"Search ZoomInfo for this person/company and show me what you find for review."
    )


@app.get("/")
def root():
    return {"status": "CoStar Contact Finder API running"}


@app.get("/vendor-usage")
def vendor_usage_endpoint(db: Session = Depends(get_db)):
    return usage_summary(db)


@app.post("/lookup", response_model=LookupResponse)
def lookup(req: LookupRequest, db: Session = Depends(get_db)):
    owner_name = (req.known_owner_name or "").strip() or None
    owner_type = (req.known_owner_type or "").strip().lower() or None
    owner_source: Optional[str] = "costar" if owner_name else None
    building_sqft: Optional[float] = None

    if not owner_name:
        try:
            parcel = regrid_client.fetch_single_parcel(db, req.address, req.city, req.state, req.zip_code)
        except RuntimeError as exc:
            raise HTTPException(502, f"Regrid request failed: {str(exc)[:300]}")
        if parcel:
            building_sqft = parcel.get("building_sqft")
            if parcel.get("owner_name"):
                owner_name = parcel["owner_name"]
                owner_type = parcel.get("owner_type")
                owner_source = "regrid"

    if not owner_name:
        attom_result = attom_client.fetch_owner_detail_guarded(db, req.address, req.city, req.state, req.zip_code)
        if attom_result:
            if not building_sqft and attom_result.get("building_sqft"):
                building_sqft = attom_result["building_sqft"]
            if attom_result.get("owner_name"):
                owner_name = attom_result["owner_name"]
                owner_type = classify_owner_type(owner_name)
                owner_source = "attom"

    if owner_name and not owner_type:
        owner_type = classify_owner_type(owner_name)

    contact = enrich_owner(owner_name, owner_type or "", req.city, req.state) if owner_name else None

    known_contact = (contact.managing_member or contact.registered_agent) if contact else None
    zoominfo_prompt = _build_zoominfo_prompt(req.address, req.city, req.state, owner_name, owner_type, known_contact)

    return LookupResponse(
        address=req.address, city=req.city, state=req.state, zip_code=req.zip_code,
        owner_name=owner_name, owner_type=owner_type, owner_source=owner_source,
        building_sqft=building_sqft,
        registered_agent=contact.registered_agent if contact else None,
        managing_member=contact.managing_member if contact else None,
        phone=contact.phone if contact else None,
        phone_missing_reason=contact.phone_missing_reason if contact else None,
        email=contact.email if contact else None,
        email_missing_reason=contact.email_missing_reason if contact else None,
        contact_form_url=contact.contact_form_url if contact else None,
        linkedin_url=contact.linkedin_url if contact else None,
        registry_lookup_status=(
            contact.registry_lookup_status if contact
            else ("not_applicable" if owner_name else "no_owner_found")
        ),
        contact_source=contact.contact_source if contact else None,
        zoominfo_prompt=zoominfo_prompt,
    )
