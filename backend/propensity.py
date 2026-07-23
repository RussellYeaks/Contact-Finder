"""Rule-based "propensity to sell" scorer for a single building.

Deterministic and explainable by design (not an LLM judgment call) — every
run of the same inputs produces the same score, and the score is returned
alongside a factor-by-factor breakdown so the extension can show *why* a
building scored the way it did, not just the number.

Weighted factors (sum to 100 when every signal is known):
  Ownership tenure     25 pts  — years since last sale, or entity formation
                                 date as a fallback proxy when no sale date
                                 is available. Longer hold = more likely to
                                 trade.
  Absentee ownership    15 pts  — mailing address outside the property's
                                 state (regrid_client.fetch_single_parcel's
                                 is_absentee) = higher score.
  Owner type            10 pts  — individual/estate-like ownership scores
                                 slightly higher than large corporate
                                 ownership. A rough heuristic, not a hard rule.
  Market signals        25 pts  — vacancy %, days on market, asking-vs-market
                                 gap, prior relist count. All manually
                                 entered — the extension never reads CoStar's
                                 page (see README), so these can't be
                                 automated.
  Distress signals       25 pts  — tax delinquency, code violations, other
                                 manually-flagged distress notes. Manual for
                                 the same reason.

A signal that's unknown contributes 0, not an average/guessed value — a
missing input is preferable to a confidently-wrong score, same principle
enrich.py already follows for contact data.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional


@dataclass
class PropensitySignals:
    # Ownership tenure inputs (first non-None wins: last_sale_date, then
    # entity_formed_date as a proxy for LLC/corporate owners with no sale on
    # record).
    last_sale_date: Optional[str] = None       # "YYYY-MM-DD"
    entity_formed_date: Optional[str] = None   # "YYYY-MM-DD"

    is_absentee: Optional[bool] = None
    owner_type: Optional[str] = None           # "individual" | "llc" | "lp" | "corporate"

    # Manually entered market signals (typed in from what's visible in CoStar)
    vacancy_pct: Optional[float] = None
    days_on_market: Optional[int] = None
    asking_vs_market_pct: Optional[float] = None  # negative = asking below market
    prior_relist_count: Optional[int] = None

    # Manually entered distress signals
    tax_delinquent: Optional[bool] = None
    code_violations: Optional[bool] = None
    distress_notes: Optional[str] = None


@dataclass
class PropensityBreakdownItem:
    label: str
    value: Optional[str]   # human-readable value used for this factor
    weight: int            # max points this factor can contribute
    contribution: int      # points actually awarded


@dataclass
class PropensityResult:
    score: int              # 0-100
    label: str               # "Low" | "Medium" | "High" | "Very High"
    breakdown: list = field(default_factory=list)  # list[PropensityBreakdownItem]


def _years_since(iso_date: Optional[str]) -> Optional[float]:
    if not iso_date:
        return None
    try:
        parsed = datetime.strptime(iso_date[:10], "%Y-%m-%d").date()
    except ValueError:
        return None
    return (date.today() - parsed).days / 365.25


def _score_tenure(signals: PropensitySignals) -> PropensityBreakdownItem:
    weight = 25
    years = _years_since(signals.last_sale_date)
    source = "last sale"
    if years is None:
        years = _years_since(signals.entity_formed_date)
        source = "entity formed"
    if years is None:
        return PropensityBreakdownItem("Ownership tenure", None, weight, 0)

    if years >= 10:
        contribution = 25
    elif years >= 5:
        contribution = 18
    elif years >= 2:
        contribution = 10
    else:
        contribution = 4
    value = f"{years:.1f} yrs (from {source})"
    return PropensityBreakdownItem("Ownership tenure", value, weight, contribution)


def _score_absentee(signals: PropensitySignals) -> PropensityBreakdownItem:
    weight = 15
    if signals.is_absentee is None:
        return PropensityBreakdownItem("Absentee ownership", None, weight, 0)
    if signals.is_absentee:
        return PropensityBreakdownItem("Absentee ownership", "yes", weight, 15)
    return PropensityBreakdownItem("Absentee ownership", "no", weight, 5)


def _score_owner_type(signals: PropensitySignals) -> PropensityBreakdownItem:
    weight = 10
    owner_type = (signals.owner_type or "").lower()
    contributions = {"individual": 8, "llc": 5, "lp": 5, "corporate": 3}
    contribution = contributions.get(owner_type, 0)
    value = owner_type or None
    return PropensityBreakdownItem("Owner type", value, weight, contribution)


def _score_market_signals(signals: PropensitySignals) -> list:
    items = []

    # Vacancy % — 8 pts
    vac = signals.vacancy_pct
    if vac is None:
        contribution = 0
    elif vac >= 20:
        contribution = 8
    elif vac >= 10:
        contribution = 5
    elif vac > 0:
        contribution = 2
    else:
        contribution = 0
    items.append(PropensityBreakdownItem(
        "Vacancy", f"{vac:.0f}%" if vac is not None else None, 8, contribution,
    ))

    # Days on market — 7 pts
    dom = signals.days_on_market
    if dom is None:
        contribution = 0
    elif dom >= 180:
        contribution = 7
    elif dom >= 90:
        contribution = 5
    elif dom >= 30:
        contribution = 2
    else:
        contribution = 0
    items.append(PropensityBreakdownItem(
        "Days on market", str(dom) if dom is not None else None, 7, contribution,
    ))

    # Asking vs. market gap — 6 pts (asking below market = eager to sell)
    gap = signals.asking_vs_market_pct
    if gap is None:
        contribution = 0
    elif gap <= -10:
        contribution = 6
    elif gap < 0:
        contribution = 3
    else:
        contribution = 0
    items.append(PropensityBreakdownItem(
        "Asking vs. market", f"{gap:+.0f}%" if gap is not None else None, 6, contribution,
    ))

    # Prior relist count — 4 pts
    relists = signals.prior_relist_count
    if relists is None:
        contribution = 0
    elif relists >= 2:
        contribution = 4
    elif relists == 1:
        contribution = 2
    else:
        contribution = 0
    items.append(PropensityBreakdownItem(
        "Prior relistings", str(relists) if relists is not None else None, 4, contribution,
    ))

    return items


def _score_distress_signals(signals: PropensitySignals) -> list:
    items = []

    items.append(PropensityBreakdownItem(
        "Tax delinquent",
        "yes" if signals.tax_delinquent else ("no" if signals.tax_delinquent is not None else None),
        12,
        12 if signals.tax_delinquent else 0,
    ))
    items.append(PropensityBreakdownItem(
        "Code violations",
        "yes" if signals.code_violations else ("no" if signals.code_violations is not None else None),
        8,
        8 if signals.code_violations else 0,
    ))
    has_notes = bool((signals.distress_notes or "").strip())
    items.append(PropensityBreakdownItem(
        "Other distress notes",
        signals.distress_notes.strip() if has_notes else None,
        5,
        5 if has_notes else 0,
    ))
    return items


def _label_for(score: int) -> str:
    if score >= 70:
        return "Very High"
    if score >= 50:
        return "High"
    if score >= 30:
        return "Medium"
    return "Low"


def score_propensity(signals: PropensitySignals) -> PropensityResult:
    """Score one building's propensity to sell from whatever signals are known.

    Unknown signals contribute 0 points rather than an average/guessed
    value — the score reflects the strength of what's actually known, not a
    confident-looking number papering over missing data.
    """
    breakdown = [
        _score_tenure(signals),
        _score_absentee(signals),
        _score_owner_type(signals),
        *_score_market_signals(signals),
        *_score_distress_signals(signals),
    ]
    score = sum(item.contribution for item in breakdown)
    return PropensityResult(score=score, label=_label_for(score), breakdown=breakdown)
