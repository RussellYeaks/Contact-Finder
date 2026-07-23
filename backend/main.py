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
  4. Score the building's propensity to sell (propensity.score_propensity)
     from the auto-fetched signals (tenure, absentee, owner type) plus any
     manual CoStar/distress signals in the request body.
  5. Persist the result to the acquisition pipeline (database.AcquisitionTarget),
     keyed by normalized address so a re-lookup updates rather than duplicates.
  6. Build a ready-to-copy ZoomInfo prompt for whatever's still missing.

Also exposes GET /pipeline (the scored-building leaderboard, highest first)
and DELETE /pipeline/{id}. The pipeline table is a deliberate, scoped
departure from this tool's original stateless design — see database.py's
module docstring.
"""
import json
import logging
from typing import List, Optional

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy.orm import Session

import attom_client
import regrid_client
from database import (
    AcquisitionTarget,
    SessionLocal,
    init_db,
    normalize_address_key,
    upsert_acquisition_target,
)
from enrich import enrich_owner
from propensity import PropensitySignals, score_propensity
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

    # Manual propensity signals — typed in from what's visible in CoStar
    # (the extension never reads CoStar's page, so these can't be automated).
    vacancy_pct: Optional[float] = None
    days_on_market: Optional[int] = None
    asking_vs_market_pct: Optional[float] = None
    prior_relist_count: Optional[int] = None
    tax_delinquent: Optional[bool] = None
    code_violations: Optional[bool] = None
    distress_notes: Optional[str] = None


class PropensityBreakdownItemOut(BaseModel):
    label: str
    value: Optional[str] = None
    weight: int
    contribution: int


class LookupResponse(BaseModel):
    address: str
    city: str
    state: str
    zip_code: str
    owner_name: Optional[str] = None
    owner_type: Optional[str] = None
    owner_source: Optional[str] = None  # "costar" | "regrid" | "attom" | None
    building_sqft: Optional[float] = None
    is_absentee: Optional[bool] = None
    last_sale_date: Optional[str] = None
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
    propensity_score: int
    propensity_label: str
    propensity_breakdown: List[PropensityBreakdownItemOut]
    zoominfo_prompt: str


class PipelineTarget(BaseModel):
    id: int
    address: str
    city: Optional[str] = None
    state: Optional[str] = None
    zip_code: Optional[str] = None
    owner_name: Optional[str] = None
    owner_type: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    linkedin_url: Optional[str] = None
    is_absentee: Optional[bool] = None
    propensity_score: Optional[int] = None
    propensity_label: Optional[str] = None
    propensity_breakdown: List[PropensityBreakdownItemOut] = []
    updated_at: Optional[str] = None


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


def _breakdown_to_dicts(breakdown) -> list:
    return [
        {"label": item.label, "value": item.value, "weight": item.weight,
         "contribution": item.contribution}
        for item in breakdown
    ]


@app.post("/lookup", response_model=LookupResponse)
def lookup(req: LookupRequest, db: Session = Depends(get_db)):
    owner_name = (req.known_owner_name or "").strip() or None
    owner_type = (req.known_owner_type or "").strip().lower() or None
    owner_source: Optional[str] = "costar" if owner_name else None
    building_sqft: Optional[float] = None
    is_absentee: Optional[bool] = None
    last_sale_date: Optional[str] = None

    if not owner_name:
        try:
            parcel = regrid_client.fetch_single_parcel(db, req.address, req.city, req.state, req.zip_code)
        except RuntimeError as exc:
            raise HTTPException(502, f"Regrid request failed: {str(exc)[:300]}")
        if parcel:
            building_sqft = parcel.get("building_sqft")
            is_absentee = parcel.get("is_absentee")
            last_sale_date = parcel.get("last_sale_date")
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

    # Score propensity to sell from the auto-fetched + manually-entered signals.
    signals = PropensitySignals(
        last_sale_date=last_sale_date,
        entity_formed_date=contact.entity_formed_date if contact else None,
        is_absentee=is_absentee,
        owner_type=owner_type,
        vacancy_pct=req.vacancy_pct,
        days_on_market=req.days_on_market,
        asking_vs_market_pct=req.asking_vs_market_pct,
        prior_relist_count=req.prior_relist_count,
        tax_delinquent=req.tax_delinquent,
        code_violations=req.code_violations,
        distress_notes=req.distress_notes,
    )
    propensity = score_propensity(signals)
    breakdown_dicts = _breakdown_to_dicts(propensity.breakdown)

    known_contact = (contact.managing_member or contact.registered_agent) if contact else None
    zoominfo_prompt = _build_zoominfo_prompt(req.address, req.city, req.state, owner_name, owner_type, known_contact)

    registry_lookup_status = (
        contact.registry_lookup_status if contact
        else ("not_applicable" if owner_name else "no_owner_found")
    )

    # Persist / update this building in the acquisition pipeline (see
    # database.py's docstring for why this tool now keeps a small table).
    upsert_acquisition_target(
        db,
        normalize_address_key(req.address, req.city, req.state, req.zip_code),
        address=req.address, city=req.city, state=req.state, zip_code=req.zip_code,
        owner_name=owner_name, owner_type=owner_type, owner_source=owner_source,
        building_sqft=building_sqft, is_absentee=is_absentee, last_sale_date=last_sale_date,
        registered_agent=contact.registered_agent if contact else None,
        managing_member=contact.managing_member if contact else None,
        phone=contact.phone if contact else None,
        email=contact.email if contact else None,
        linkedin_url=contact.linkedin_url if contact else None,
        contact_source=contact.contact_source if contact else None,
        registry_lookup_status=registry_lookup_status,
        propensity_score=propensity.score, propensity_label=propensity.label,
        propensity_breakdown=breakdown_dicts,
        vacancy_pct=req.vacancy_pct, days_on_market=req.days_on_market,
        asking_vs_market_pct=req.asking_vs_market_pct, prior_relist_count=req.prior_relist_count,
        tax_delinquent=req.tax_delinquent, code_violations=req.code_violations,
        distress_notes=req.distress_notes,
    )

    return LookupResponse(
        address=req.address, city=req.city, state=req.state, zip_code=req.zip_code,
        owner_name=owner_name, owner_type=owner_type, owner_source=owner_source,
        building_sqft=building_sqft, is_absentee=is_absentee, last_sale_date=last_sale_date,
        registered_agent=contact.registered_agent if contact else None,
        managing_member=contact.managing_member if contact else None,
        phone=contact.phone if contact else None,
        phone_missing_reason=contact.phone_missing_reason if contact else None,
        email=contact.email if contact else None,
        email_missing_reason=contact.email_missing_reason if contact else None,
        contact_form_url=contact.contact_form_url if contact else None,
        linkedin_url=contact.linkedin_url if contact else None,
        registry_lookup_status=registry_lookup_status,
        contact_source=contact.contact_source if contact else None,
        propensity_score=propensity.score,
        propensity_label=propensity.label,
        propensity_breakdown=breakdown_dicts,
        zoominfo_prompt=zoominfo_prompt,
    )


def _target_to_pipeline(row: AcquisitionTarget) -> PipelineTarget:
    try:
        breakdown = json.loads(row.propensity_breakdown) if row.propensity_breakdown else []
    except (ValueError, TypeError):
        breakdown = []
    return PipelineTarget(
        id=row.id, address=row.address, city=row.city, state=row.state, zip_code=row.zip_code,
        owner_name=row.owner_name, owner_type=row.owner_type,
        phone=row.phone, email=row.email, linkedin_url=row.linkedin_url,
        is_absentee=row.is_absentee,
        propensity_score=row.propensity_score, propensity_label=row.propensity_label,
        propensity_breakdown=breakdown,
        updated_at=row.updated_at.isoformat() if row.updated_at else None,
    )


@app.get("/pipeline", response_model=List[PipelineTarget])
def pipeline(db: Session = Depends(get_db)):
    """All scored buildings, highest propensity first — the leaderboard."""
    rows = (
        db.query(AcquisitionTarget)
        .order_by(AcquisitionTarget.propensity_score.desc().nullslast(),
                  AcquisitionTarget.updated_at.desc())
        .all()
    )
    return [_target_to_pipeline(r) for r in rows]


@app.delete("/pipeline/{target_id}")
def delete_pipeline_target(target_id: int, db: Session = Depends(get_db)):
    row = db.query(AcquisitionTarget).filter_by(id=target_id).one_or_none()
    if row is None:
        raise HTTPException(404, "target not found")
    db.delete(row)
    db.commit()
    return {"deleted": target_id}
