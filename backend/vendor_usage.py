"""Hard-stop budget guard for metered vendor trials (Regrid, ATTOM).

Both vendors are trial-limited (Regrid: 2,000 parcels total; ATTOM: 1,000
calls total). Spend is persisted in the vendor_usage table (database.py) so
it survives restarts. check_budget() is called pre-flight before a radius
pull, and again per-record inside the ATTOM fill-in loop, so a single large
pull can never silently exceed the trial and start incurring paid overage.
"""
from sqlalchemy import text
from sqlalchemy.orm import Session

# Small reserve kept below the trial cap so the last few units are never
# spent by a single pull that would otherwise round the guard down to zero.
SAFETY_MARGIN = {"regrid": 50, "attom": 10}


class BudgetExceeded(Exception):
    def __init__(self, vendor: str, remaining: int):
        self.vendor = vendor
        self.remaining = remaining
        super().__init__(
            f"{vendor} trial budget exhausted: {remaining} unit(s) remaining "
            f"(below the {SAFETY_MARGIN.get(vendor, 0)}-unit safety margin)"
        )


def _row(db: Session, vendor: str):
    row = db.execute(
        text("SELECT units_used, trial_cap FROM vendor_usage WHERE vendor = :vendor"),
        {"vendor": vendor},
    ).fetchone()
    if row is None:
        raise ValueError(f"no vendor_usage row for {vendor!r} — was _migrate() run?")
    return row[0], row[1]


def remaining(db: Session, vendor: str) -> int:
    used, cap = _row(db, vendor)
    return cap - used


def check_budget(db: Session, vendor: str, need: int) -> None:
    """Raise BudgetExceeded if spending `need` more units would leave less
    than the safety margin remaining."""
    margin = SAFETY_MARGIN.get(vendor, 0)
    left = remaining(db, vendor)
    if left - need <= margin:
        raise BudgetExceeded(vendor, left)


def usage_summary(db: Session) -> dict:
    out = {}
    for vendor in ("regrid", "attom"):
        used, cap = _row(db, vendor)
        out[vendor] = {
            "used": used,
            "cap": cap,
            "remaining": cap - used,
            "safety_margin": SAFETY_MARGIN.get(vendor, 0),
        }
    return out
