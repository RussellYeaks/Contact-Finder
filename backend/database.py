"""Minimal persistence layer — just the vendor spend guard.

This tool is stateless per lookup (no property/contact table at all — see
enrich.py's module docstring for why). The only thing that needs to
persist across requests and restarts is how much of Regrid's/ATTOM's
metered budget has been spent, so the guard in vendor_usage.py stays
accurate. Ported from mh-acquisitions's backend/database.py, keeping only
the VendorUsage table and the create-then-seed-if-absent idiom — not its
20+ Property-column migrations, which don't apply to a schema this small.
"""
import os

from sqlalchemy import create_engine, Column, Integer, String, DateTime, text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker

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
