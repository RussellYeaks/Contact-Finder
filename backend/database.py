"""Persistence layer — the vendor spend guard, plus a small acquisition
pipeline/leaderboard.

Originally this tool was stateless per lookup (no property/contact table at
all — see enrich.py's module docstring for the original reasoning). That
changed with propensity-to-sell scoring: a "pipeline" of scored buildings to
compare against each other is the whole point of a propensity score, so
AcquisitionTarget reintroduces a small persisted table for that — a
deliberate, scoped departure from the original decision, not a return to
mh-acquisitions's 50-column Property model. VendorUsage is unchanged.
"""
import json
import os
from datetime import datetime, timezone

from sqlalchemy import (
    create_engine, Column, Integer, String, DateTime, Float, Boolean, Text, text,
)
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session

DATABASE_URL = "sqlite:///./costar_contact_finder.db"

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False, "timeout": 30},
)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()

# Trial/plan caps — override via env once real plan limits are known.
REGRID_TRIAL_CAP = int(os.environ.get("REGRID_TRIAL_CAP", "2000"))
ATTOM_TRIAL_CAP = int(os.environ.get("ATTOM_TRIAL_CAP", "1000"))


class VendorUsage(Base):
    """Cumulative spend against a metered vendor (Regrid, ATTOM).

    Persisted (not in-memory) so budget enforcement survives app restarts.
    units_used means parcels-returned for regrid, calls-made for attom —
    whatever that vendor actually bills on. See vendor_usage.py.
    """
    __tablename__ = "vendor_usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    vendor = Column(String, nullable=False, unique=True)  # "regrid" | "attom"
    units_used = Column(Integer, nullable=False, default=0)
    trial_cap = Column(Integer, nullable=False, default=0)
    updated_at = Column(DateTime)


class AcquisitionTarget(Base):
    """One scored building in the acquisition pipeline/leaderboard.

    Keyed by a normalized address so re-looking-up the same building updates
    the existing row rather than piling up duplicates (see
    upsert_acquisition_target). Holds the owner/contact fields the /lookup
    response already returns, the propensity score/label/breakdown, and the
    manual signals the score was computed from — enough to render a sortable
    leaderboard and show why each building scored the way it did, without
    re-running any paid vendor lookup.
    """
    __tablename__ = "acquisition_target"

    id = Column(Integer, primary_key=True, autoincrement=True)
    address_key = Column(String, nullable=False, unique=True)  # normalized "addr|city|state|zip"

    address = Column(String, nullable=False)
    city = Column(String)
    state = Column(String)
    zip_code = Column(String)

    owner_name = Column(String)
    owner_type = Column(String)
    owner_source = Column(String)
    building_sqft = Column(Float)
    is_absentee = Column(Boolean)
    last_sale_date = Column(String)

    registered_agent = Column(String)
    managing_member = Column(String)
    phone = Column(String)
    email = Column(String)
    linkedin_url = Column(String)
    contact_source = Column(String)
    registry_lookup_status = Column(String)

    propensity_score = Column(Integer)
    propensity_label = Column(String)
    propensity_breakdown = Column(Text)  # JSON: list of {label, value, weight, contribution}

    # Manual signals the score was computed from (echoed back so the pipeline
    # view can show what was entered and let the user refine it).
    vacancy_pct = Column(Float)
    days_on_market = Column(Integer)
    asking_vs_market_pct = Column(Float)
    prior_relist_count = Column(Integer)
    tax_delinquent = Column(Boolean)
    code_violations = Column(Boolean)
    distress_notes = Column(Text)

    created_at = Column(DateTime)
    updated_at = Column(DateTime)


# Columns an upsert is allowed to set (everything except the identity/key and
# created_at, which are handled specially).
_TARGET_UPDATABLE = (
    "address", "city", "state", "zip_code",
    "owner_name", "owner_type", "owner_source", "building_sqft", "is_absentee",
    "last_sale_date",
    "registered_agent", "managing_member", "phone", "email", "linkedin_url",
    "contact_source", "registry_lookup_status",
    "propensity_score", "propensity_label", "propensity_breakdown",
    "vacancy_pct", "days_on_market", "asking_vs_market_pct", "prior_relist_count",
    "tax_delinquent", "code_violations", "distress_notes",
)


def normalize_address_key(address: str, city: str, state: str, zip_code: str) -> str:
    """Build the unique key used to dedupe a building across repeated lookups.

    Lowercased, whitespace-collapsed, pipe-joined — a change in casing or
    stray spacing shouldn't create a second row for the same parcel.
    """
    parts = [(p or "").strip().lower() for p in (address, city, state, zip_code)]
    parts = [" ".join(p.split()) for p in parts]
    return "|".join(parts)


def bump_usage(db, vendor: str, n: int = 1) -> None:
    """Atomically add n to a vendor's cumulative spend and commit immediately,
    so a mid-request crash still preserves the real spend against the cap."""
    db.execute(
        text(
            "UPDATE vendor_usage SET units_used = units_used + :n, "
            "updated_at = CURRENT_TIMESTAMP WHERE vendor = :vendor"
        ),
        {"n": n, "vendor": vendor},
    )
    db.commit()


def upsert_acquisition_target(db: Session, address_key: str, **fields) -> AcquisitionTarget:
    """Insert a scored building, or update the existing row for the same
    normalized address. Returns the persisted row.

    propensity_breakdown may be passed as a Python list — it's JSON-encoded
    here so callers don't have to remember to serialize it.
    """
    breakdown = fields.get("propensity_breakdown")
    if breakdown is not None and not isinstance(breakdown, str):
        fields["propensity_breakdown"] = json.dumps(breakdown)

    now = datetime.now(timezone.utc)
    row = db.query(AcquisitionTarget).filter_by(address_key=address_key).one_or_none()
    if row is None:
        row = AcquisitionTarget(address_key=address_key, created_at=now)
        db.add(row)

    for key in _TARGET_UPDATABLE:
        if key in fields:
            setattr(row, key, fields[key])
    row.updated_at = now

    db.commit()
    db.refresh(row)
    return row


def init_db() -> None:
    """Create the vendor_usage table if missing, then seed rows for regrid
    and attom if they're absent — never overwrites an existing row's
    units_used, so a restart doesn't reset real spend."""
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        existing = {
            row[0] for row in conn.exec_driver_sql("SELECT vendor FROM vendor_usage")
        }
        for vendor, cap in (("regrid", REGRID_TRIAL_CAP), ("attom", ATTOM_TRIAL_CAP)):
            if vendor not in existing:
                conn.exec_driver_sql(
                    "INSERT INTO vendor_usage (vendor, units_used, trial_cap, updated_at) "
                    "VALUES (:vendor, 0, :cap, CURRENT_TIMESTAMP)",
                    {"vendor": vendor, "cap": cap},
                )
