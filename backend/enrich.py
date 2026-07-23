"""
State business registry enrichment for LLC/corporate property owners.

Waterfall per lookup (each stage runs only if the previous left gaps):
  1.  State registry (NC → sosnc.gov, VA → cis.scc.virginia.gov, PA → corporations.pa.gov)
  2.  OpenCorporates  (all 50 US states; fills officer/agent gaps missed by stage 1)
  2.5 OpenSOSData     (PAID, opt-in via OPENSOSDATA_ENABLED — last-resort person resolver)
  3.  Manta           (free business directory; fills phone gaps)
  4.  Google Places   (phone fallback; requires GOOGLE_PLACES_API_KEY — off by default)
  5.  BBB             (last-resort phone fallback)
  6.  Claude web search (PAID, opt-in via CLAUDE_ENRICHMENT_ENABLED — resolves a
                        missing phone/email/LinkedIn via the Claude API's built-in
                        web_search tool when every cheaper stage came up empty)

Each stage returns a LookupResult. _merge_result() combines them without
overwriting data already found.

Ported from mh-acquisitions's backend/enrich.py, which enriched a Property
ORM row as part of a county-wide sourcing pipeline. Two changes for this
project's one-address-at-a-time use case:
  - enrich_property() no longer takes a `Property`/`db` — it mutates any
    plain object exposing the same ~10 attributes (the type hint on the
    original was never enforced; this is a real behavior-preserving lift,
    not a rewrite). Stage 0 (a local VA/PA bulk registry cache, requiring
    a `db` session and a pre-populated cache table) is dropped per this
    project's decision to start lean — straight to the live state scraper.
  - enrich_batch() (propensity-ordered batch enrichment across a scored
    property table) is dropped entirely — this project has no such table.

Normalization:
  phone → E.164 (+1XXXXXXXXXX, 10 US digits only)
  email → lowercase, validated by regex

Retry: up to 5 attempts, exponential back-off 2/4/8/16/32 s on 429/503.
"""

import json
import os
import re
import time
import logging
from dataclasses import dataclass
from typing import Optional

import requests
from bs4 import BeautifulSoup
from pydantic import BaseModel, field_validator, ValidationError

from utils import append_validation_errors

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration constants — edit these to tune behaviour
# ---------------------------------------------------------------------------

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:125.0) Gecko/20100101 Firefox/125.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_4) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15",
]

# Populate with proxy strings ("http://user:pass@host:port") to enable rotation.
PROXY_LIST: list[str] = []

RETRY_DELAYS = [2, 4, 8, 16, 32]   # seconds between attempts (5 max)
RETRY_STATUSES = {429, 503}

# Free OpenCorporates token → 200 req/day instead of 50 unauthenticated.
# Register at https://opencorporates.com/users/sign_up  (free).
# Leave empty to use the unauthenticated quota.
OPENCORPORATES_API_TOKEN: str = ""

# Google Places API key — off by default, real pay-as-you-go spend once the
# free per-SKU allotment is used (phone/website are "Contact Data" fields).
# Get a key at https://console.cloud.google.com/  (Maps → Places API).
GOOGLE_PLACES_API_KEY: str = os.environ.get("GOOGLE_PLACES_API_KEY", "")
GOOGLE_PLACES_MAX_CALLS = int(os.environ.get("GOOGLE_PLACES_MAX_CALLS", "0") or "0")

# OpenSOSData — PAID multi-state SOS resolver for LLC/LP/corporate → agent/member.
# OFF by default: ~$0.10/lookup in practice, bills even on a timeout or no-match.
# Enable per-run with OPENSOSDATA_ENABLED=1. OPENSOS_MAX_CALLS caps billable
# calls per process (0 = rely only on the wallet/lookupsRemaining governor).
OPENSOSDATA_API_KEY: str = os.environ.get("OpenSOSData_API_KEY", "")
OPENSOSDATA_ENABLED: bool = os.environ.get(
    "OPENSOSDATA_ENABLED", ""
).strip().lower() in ("1", "true", "yes", "on")
OPENSOSDATA_ENDPOINT = "https://api.opensosdata.com/v1/lookup"
OPENSOSDATA_TIMEOUT = 150  # live server-side scrape is slow
OPENSOSDATA_MAX_CALLS = int(os.environ.get("OPENSOS_MAX_CALLS", "0") or "0")

# Claude web-search enrichment — PAID last-resort contact resolver. OFF by
# default: each call is a metered Claude API request (short prompt + web
# search context + short answer) plus a per-search fee, on the order of a few
# cents per lookup. Enable per-run with CLAUDE_ENRICHMENT_ENABLED=1.
# CLAUDE_ENRICHMENT_MAX_CALLS caps billable calls per process (0 = uncapped,
# rely on the enable flag alone). Sonnet 5 is the default — this is a bounded
# "find a phone number" lookup, not a hard reasoning task, so it doesn't need
# Opus; override with CLAUDE_ENRICHMENT_MODEL if desired.
ANTHROPIC_API_KEY: str = os.environ.get("ANTHROPIC_API_KEY", "")
CLAUDE_ENRICHMENT_ENABLED: bool = os.environ.get(
    "CLAUDE_ENRICHMENT_ENABLED", ""
).strip().lower() in ("1", "true", "yes", "on")
CLAUDE_ENRICHMENT_MODEL = os.environ.get("CLAUDE_ENRICHMENT_MODEL", "claude-sonnet-5")
CLAUDE_ENRICHMENT_MAX_CALLS = int(os.environ.get("CLAUDE_ENRICHMENT_MAX_CALLS", "0") or "0")

# ---------------------------------------------------------------------------
# Module-level rotation indices
# ---------------------------------------------------------------------------

_ua_index = 0
_proxy_index = 0

# OpenSOSData budget governor (paid API) — updated from each response's meters so
# a run stops spending the instant the wallet / lookupsRemaining is exhausted.
_opensos_remaining_lookups: Optional[int] = None
_opensos_wallet_empty: bool = False
_opensos_calls_made: int = 0

# Google Places budget governor (paid, billable per Find Place + Place Details
# call) — the only spend backstop, since the API has no self-reported quota.
_google_places_calls_made: int = 0
_google_places_cap_hit: bool = False

# Claude web-search budget governor (paid per Claude API request) — the only
# spend backstop for this stage, same shape as Google Places above.
_claude_calls_made: int = 0
_claude_cap_hit: bool = False

_PHONE_RE = re.compile(r"\(?\d{3}\)?[\s.\-]\d{3}[\s.\-]\d{4}")
_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}")


# ---------------------------------------------------------------------------
# Return type for all per-stage lookup functions
# ---------------------------------------------------------------------------

@dataclass
class LookupResult:
    registered_agent: Optional[str] = None
    managing_member: Optional[str] = None
    phone: Optional[str] = None
    phone_missing_reason: Optional[str] = None
    email: Optional[str] = None
    email_missing_reason: Optional[str] = None
    contact_form_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    registry_lookup_status: str = "not_found"   # found | not_found | failed | not_applicable | state_not_supported
    contact_source: Optional[str] = None
    entity_formed_date: Optional[str] = None    # OpenCorporates incorporation_date — tenure fallback
                                                 # when no sale date is available (propensity.py)


# ---------------------------------------------------------------------------
# Pydantic validation model — enforces E.164 phone and valid email
# ---------------------------------------------------------------------------

class EnrichRecord(BaseModel):
    registered_agent: Optional[str] = None
    managing_member: Optional[str] = None
    phone: Optional[str] = None
    phone_missing_reason: Optional[str] = None
    email: Optional[str] = None
    email_missing_reason: Optional[str] = None
    contact_form_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    registry_lookup_status: str
    contact_source: Optional[str] = None
    entity_formed_date: Optional[str] = None

    @field_validator("phone")
    @classmethod
    def phone_must_be_e164(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        if not re.fullmatch(r"\+1\d{10}", v):
            raise ValueError(f"phone not E.164 (+1XXXXXXXXXX): {v!r}")
        return v

    @field_validator("email")
    @classmethod
    def email_must_be_valid(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        normalized = v.strip().lower()
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized):
            raise ValueError(f"email invalid: {v!r}")
        return normalized


# ---------------------------------------------------------------------------
# Private helpers — HTTP
# ---------------------------------------------------------------------------

def _next_headers() -> dict:
    global _ua_index
    ua = USER_AGENTS[_ua_index % len(USER_AGENTS)]
    _ua_index += 1
    return {"User-Agent": ua, "Accept-Language": "en-US,en;q=0.9"}


def _next_proxies() -> Optional[dict]:
    global _proxy_index
    if not PROXY_LIST:
        return None
    proxy = PROXY_LIST[_proxy_index % len(PROXY_LIST)]
    _proxy_index += 1
    return {"http": proxy, "https": proxy}


def _get_with_retry(url: str, method: str = "GET", **kwargs) -> requests.Response:
    """Wrap requests.get/post with UA rotation, proxy injection, and retry on rate-limit responses."""
    headers = {**_next_headers(), **kwargs.pop("headers", {})}
    proxies = _next_proxies()
    if proxies:
        kwargs["proxies"] = proxies
    kwargs.setdefault("timeout", 15)

    last_exc: Optional[Exception] = None
    for attempt, delay in enumerate(RETRY_DELAYS):
        try:
            fn = requests.get if method.upper() == "GET" else requests.post
            resp = fn(url, headers=headers, **kwargs)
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


# ---------------------------------------------------------------------------
# Private helpers — normalization
# ---------------------------------------------------------------------------

def _normalize_phone(raw: Optional[str]) -> Optional[str]:
    """Return E.164 (+1XXXXXXXXXX) or None if the input doesn't contain 10 US digits."""
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    if len(digits) != 10:
        return None
    return f"+1{digits}"


def _normalize_email(raw: Optional[str]) -> Optional[str]:
    """Return lowercase email or None if it doesn't match a basic email pattern."""
    if not raw:
        return None
    normalized = raw.strip().lower()
    if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", normalized):
        return normalized
    return None


def _extract_phone_email(text: str) -> tuple[Optional[str], Optional[str]]:
    """Scan a block of text for a US phone number and email address."""
    phone_match = _PHONE_RE.search(text)
    email_match = _EMAIL_RE.search(text)
    phone = _normalize_phone(phone_match.group(0)) if phone_match else None
    email = _normalize_email(email_match.group(0)) if email_match else None
    return phone, email


# ---------------------------------------------------------------------------
# Private helpers — HTML parsing
# ---------------------------------------------------------------------------

def _find_labeled_value(soup: BeautifulSoup, *labels: str) -> Optional[str]:
    """Return the value adjacent to the first matching label in the parsed HTML.

    Handles:
      <th>Label</th><td>Value</td>  (definition table row)
      <dt>Label</dt><dd>Value</dd>
      <div/span/p/strong/b>Label:</div><div>Value</div>  (labeled block)
    """
    _SKIP = {"n/a", "none", ""}

    for label in labels:
        lc = label.lower().rstrip(":")

        for th in soup.find_all("th"):
            th_text = th.get_text(strip=True).lower().rstrip(":")
            if lc in th_text:
                td = th.find_next_sibling("td")
                if td:
                    val = td.get_text(" ", strip=True)
                    if val and val.lower() not in _SKIP and val.lower().rstrip(":") != lc:
                        return val

        for dt in soup.find_all("dt"):
            dt_text = dt.get_text(strip=True).lower().rstrip(":")
            if lc in dt_text:
                dd = dt.find_next_sibling("dd")
                if dd:
                    val = dd.get_text(" ", strip=True)
                    if val and val.lower() not in _SKIP and val.lower().rstrip(":") != lc:
                        return val

        for elem in soup.find_all(["div", "span", "p", "label", "strong", "b"]):
            elem_text = elem.get_text(strip=True).lower().rstrip(":")
            if elem_text == lc:
                next_sib = elem.find_next_sibling()
                if next_sib:
                    val = next_sib.get_text(" ", strip=True)
                    if val and val.lower() not in _SKIP and val.lower().rstrip(":") != lc:
                        return val

    return None


def _find_officer_name(soup: BeautifulSoup, title_priorities: tuple[str, ...]) -> Optional[str]:
    """Return the first officer name whose title matches the priority list (earlier = higher priority).

    Scans all tables for officer/principal rows, identifies name and title columns
    from header text, returns the best match by priority order.
    """
    _OFFICER_KEYWORDS = {
        "manager", "president", "officer", "member", "director",
        "principal", "ceo", "partner", "owner",
    }

    for table in soup.find_all("table"):
        if not any(kw in table.get_text(" ").lower() for kw in _OFFICER_KEYWORDS):
            continue

        rows = table.find_all("tr")
        if len(rows) < 2:
            continue

        headers = [cell.get_text(strip=True).lower() for cell in rows[0].find_all(["th", "td"])]
        if not headers:
            continue

        name_col = next((i for i, h in enumerate(headers) if "name" in h), 0)
        title_col = next(
            (i for i, h in enumerate(headers)
             if any(t in h for t in ("title", "role", "position", "type"))),
            min(1, len(headers) - 1),
        )

        candidates: list[tuple[str, int]] = []
        for row in rows[1:]:
            cells = row.find_all(["td", "th"])
            if len(cells) <= max(name_col, title_col):
                continue
            name = cells[name_col].get_text(strip=True)
            title = cells[title_col].get_text(strip=True).lower()
            if not name or name.lower() in ("name", "n/a", ""):
                continue
            for priority, kw in enumerate(title_priorities):
                if kw in title:
                    candidates.append((name, priority))
                    break

        if candidates:
            return sorted(candidates, key=lambda x: x[1])[0][0]

    return None


def _find_contact_form_url(soup: BeautifulSoup) -> Optional[str]:
    """Return the first link whose text or href contains 'contact'."""
    for a in soup.find_all("a", href=True):
        href = str(a["href"])
        if "contact" in a.get_text(strip=True).lower() or "contact" in href.lower():
            if href.startswith("http"):
                return href
    return None


def _find_linkedin_url(soup: BeautifulSoup) -> Optional[str]:
    """Return the first LinkedIn profile or company URL found on the page."""
    for a in soup.find_all("a", href=True):
        if "linkedin.com" in str(a["href"]).lower():
            return str(a["href"])
    return None


# ---------------------------------------------------------------------------
# Private helpers — result merging
# ---------------------------------------------------------------------------

def _merge_result(base: LookupResult, supplement: LookupResult) -> LookupResult:
    """Fill None fields in base from supplement without overwriting existing values."""
    # registry_lookup_status tracks person/agent resolution only — a directory
    # phone hit must not mark the registry lookup as "found".
    has_person = bool(
        base.registered_agent or supplement.registered_agent
        or base.managing_member or supplement.managing_member
    )
    return LookupResult(
        registered_agent=base.registered_agent or supplement.registered_agent,
        managing_member=base.managing_member or supplement.managing_member,
        phone=base.phone or supplement.phone,
        phone_missing_reason=(
            base.phone_missing_reason if base.phone
            else supplement.phone_missing_reason or base.phone_missing_reason
        ),
        email=base.email or supplement.email,
        email_missing_reason=(
            base.email_missing_reason if base.email
            else supplement.email_missing_reason or base.email_missing_reason
        ),
        contact_form_url=base.contact_form_url or supplement.contact_form_url,
        linkedin_url=base.linkedin_url or supplement.linkedin_url,
        registry_lookup_status="found" if has_person else base.registry_lookup_status,
        contact_source=base.contact_source,
        entity_formed_date=base.entity_formed_date or supplement.entity_formed_date,
    )


# ---------------------------------------------------------------------------
# Stage 1 — Per-state registry scrapers (NC, VA, PA)
# ---------------------------------------------------------------------------

def _lookup_nc(owner_name: str) -> LookupResult:
    """Search NC Secretary of State corporations registry.

    POST search form → follow first entity detail link → parse registered agent,
    managing member/officer name, phone, email, contact form URL, LinkedIn URL.
    """
    result = LookupResult(contact_source="state_registry_nc")
    try:
        search_resp = _get_with_retry(
            "https://www.sosnc.gov/online_services/search/by_name_results",
            method="POST",
            data={
                "p_name": owner_name,
                "p_name_type": "C",
                "p_entity_status": "N",
                "p_page_num": "1",
            },
        )
        if not search_resp.ok:
            logger.warning("NC SoS search HTTP %d for '%s'", search_resp.status_code, owner_name)
            result.registry_lookup_status = "failed"
            return result

        soup = BeautifulSoup(search_resp.text, "html.parser")

        detail_link: Optional[str] = None
        for a in soup.find_all("a", href=True):
            href = str(a["href"])
            if any(kw in href for kw in (
                "entity_detail", "Business_Information", "Business_Registration_Results",
                "BusinessDetails", "EntityDetails", "entity_id=", "sosid=",
            )):
                detail_link = href
                break

        if not detail_link:
            result.registry_lookup_status = "not_found"
            return result

        if not detail_link.startswith("http"):
            detail_link = "https://www.sosnc.gov" + detail_link

        detail_resp = _get_with_retry(detail_link)
        if not detail_resp.ok:
            result.registry_lookup_status = "failed"
            return result

        detail_soup = BeautifulSoup(detail_resp.text, "html.parser")

        result.registered_agent = _find_labeled_value(
            detail_soup, "registered agent", "agent name", "registered agent name", "agent",
        )
        result.managing_member = _find_officer_name(
            detail_soup,
            ("manager", "managing member", "member manager", "president", "ceo", "member", "owner"),
        )

        page_text = detail_soup.get_text(" ", strip=True)
        phone_raw, email_raw = _extract_phone_email(page_text)
        result.phone = _normalize_phone(phone_raw)
        result.email = _normalize_email(email_raw)
        result.phone_missing_reason = None if result.phone else "not published"
        result.email_missing_reason = None if result.email else "not published"
        result.contact_form_url = _find_contact_form_url(detail_soup)
        result.linkedin_url = _find_linkedin_url(detail_soup)
        result.registry_lookup_status = (
            "found" if (result.registered_agent or result.managing_member) else "not_found"
        )

    except Exception as exc:
        logger.error("NC SoS lookup failed for '%s': %s", owner_name, exc)
        result.registry_lookup_status = "failed"

    return result


def _lookup_va(owner_name: str) -> LookupResult:
    """Search VA State Corporation Commission CIS for the entity name."""
    result = LookupResult(contact_source="state_registry_va")
    try:
        search_resp = _get_with_retry(
            "https://cis.scc.virginia.gov/EntitySearch/Index",
            params={"searchTerm": owner_name, "searchType": "BusinessName"},
        )
        if not search_resp.ok:
            logger.warning("VA SCC search HTTP %d for '%s'", search_resp.status_code, owner_name)
            result.registry_lookup_status = "failed"
            return result

        soup = BeautifulSoup(search_resp.text, "html.parser")

        detail_link: Optional[str] = None
        for a in soup.find_all("a", href=True):
            href = str(a["href"])
            if any(kw in href for kw in (
                "BusinessInformation", "EntityDetail", "BusinessDetails",
                "businessId=", "entityId=", "entity_id=",
            )):
                detail_link = href
                break

        if not detail_link:
            result.registry_lookup_status = "not_found"
            return result

        if not detail_link.startswith("http"):
            detail_link = "https://cis.scc.virginia.gov" + detail_link

        detail_resp = _get_with_retry(detail_link)
        if not detail_resp.ok:
            result.registry_lookup_status = "failed"
            return result

        detail_soup = BeautifulSoup(detail_resp.text, "html.parser")

        result.registered_agent = _find_labeled_value(
            detail_soup,
            "registered agent", "agent name", "registered agent name",
            "resident agent", "agent",
        )
        result.managing_member = _find_officer_name(
            detail_soup,
            ("manager", "managing member", "member manager", "president", "ceo",
             "member", "officer", "director", "owner"),
        )

        page_text = detail_soup.get_text(" ", strip=True)
        phone_raw, email_raw = _extract_phone_email(page_text)
        result.phone = _normalize_phone(phone_raw)
        result.email = _normalize_email(email_raw)
        result.phone_missing_reason = None if result.phone else "not published"
        result.email_missing_reason = None if result.email else "not published"
        result.contact_form_url = _find_contact_form_url(detail_soup)
        result.linkedin_url = _find_linkedin_url(detail_soup)
        result.registry_lookup_status = (
            "found" if (result.registered_agent or result.managing_member) else "not_found"
        )

    except Exception as exc:
        logger.error("VA SCC lookup failed for '%s': %s", owner_name, exc)
        result.registry_lookup_status = "failed"

    return result


def _lookup_pa(owner_name: str) -> LookupResult:
    """Search PA Department of State corporations bureau (JSON first, HTML fallback)."""
    result = LookupResult(contact_source="state_registry_pa")
    try:
        search_resp = _get_with_retry(
            "https://www.corporations.pa.gov/search/corpsearch",
            method="POST",
            headers={"Accept": "application/json"},
            data={"SearchFor": owner_name, "SubjectType": "C", "SearchType": "BEGINS_WITH"},
        )
        if not search_resp.ok:
            logger.warning("PA DoS search HTTP %d for '%s'", search_resp.status_code, owner_name)
            result.registry_lookup_status = "failed"
            return result

        # JSON path
        try:
            data = search_resp.json()
            results_list: list = []
            if isinstance(data, list):
                results_list = data
            elif isinstance(data, dict):
                results_list = (
                    data.get("corps") or data.get("results") or data.get("entities") or []
                )

            if results_list:
                first = results_list[0]
                result.registered_agent = (
                    first.get("registered_agent_name") or first.get("RegisteredAgent")
                    or first.get("registeredAgent") or first.get("agent_name")
                )
                result.managing_member = (
                    first.get("officer_name") or first.get("president")
                    or first.get("managing_member") or first.get("principal")
                )
                result.phone = _normalize_phone(
                    first.get("registered_agent_phone") or first.get("phone") or first.get("PhoneNumber")
                )
                result.email = _normalize_email(
                    first.get("registered_agent_email") or first.get("email") or first.get("EmailAddress")
                )
                result.phone_missing_reason = None if result.phone else "not published"
                result.email_missing_reason = None if result.email else "not published"
                result.registry_lookup_status = (
                    "found" if (result.registered_agent or result.managing_member) else "not_found"
                )
                return result
        except ValueError:
            pass  # not JSON — fall through to HTML

        # HTML path
        soup = BeautifulSoup(search_resp.text, "html.parser")

        detail_link: Optional[str] = None
        for a in soup.find_all("a", href=True):
            href_lc = str(a["href"]).lower()
            if any(kw in href_lc for kw in ("entityid=", "entity_id=", "businessid=", "entitydetails", "businessdetails")):
                detail_link = str(a["href"])
                break

        working_soup = soup
        if detail_link:
            if not detail_link.startswith("http"):
                detail_link = "https://www.corporations.pa.gov" + detail_link
            dr = _get_with_retry(detail_link)
            if dr.ok:
                working_soup = BeautifulSoup(dr.text, "html.parser")

        result.registered_agent = _find_labeled_value(
            working_soup, "registered agent", "agent name", "registered office agent",
            "registered office", "agent",
        )
        result.managing_member = _find_officer_name(
            working_soup,
            ("president", "ceo", "manager", "managing member", "member",
             "officer", "director", "owner"),
        )

        page_text = working_soup.get_text(" ", strip=True)
        phone_raw, email_raw = _extract_phone_email(page_text)
        result.phone = _normalize_phone(phone_raw)
        result.email = _normalize_email(email_raw)
        result.phone_missing_reason = None if result.phone else "not published"
        result.email_missing_reason = None if result.email else "not published"
        result.contact_form_url = _find_contact_form_url(working_soup)
        result.linkedin_url = _find_linkedin_url(working_soup)
        result.registry_lookup_status = (
            "found" if (result.registered_agent or result.managing_member) else "not_found"
        )

    except Exception as exc:
        logger.error("PA DoS lookup failed for '%s': %s", owner_name, exc)
        result.registry_lookup_status = "failed"

    return result


# Stage 1 router — states with a dedicated registry scraper.
# GA is deliberately absent: eCorp (ecorp.sos.ga.gov) sits behind a Cloudflare
# JavaScript challenge (live-confirmed 403 "Just a moment…"), so a
# requests-based scraper can never work — GA owners resolve via OpenSOSData
# (Stage 2.5, covers all 50 states) once the wallet is funded.
_STATE_REGISTRY: dict[str, callable] = {
    "NC": _lookup_nc,
    "VA": _lookup_va,
    "PA": _lookup_pa,
}


# ---------------------------------------------------------------------------
# Stage 2 — OpenCorporates (all 50 US states)
# ---------------------------------------------------------------------------

# OpenCorporates jurisdiction code by US state abbreviation.
_OC_JURISDICTION: dict[str, str] = {
    "AL": "us_al", "AK": "us_ak", "AZ": "us_az", "AR": "us_ar", "CA": "us_ca",
    "CO": "us_co", "CT": "us_ct", "DE": "us_de", "FL": "us_fl", "GA": "us_ga",
    "HI": "us_hi", "ID": "us_id", "IL": "us_il", "IN": "us_in", "IA": "us_ia",
    "KS": "us_ks", "KY": "us_ky", "LA": "us_la", "ME": "us_me", "MD": "us_md",
    "MA": "us_ma", "MI": "us_mi", "MN": "us_mn", "MS": "us_ms", "MO": "us_mo",
    "MT": "us_mt", "NE": "us_ne", "NV": "us_nv", "NH": "us_nh", "NJ": "us_nj",
    "NM": "us_nm", "NY": "us_ny", "NC": "us_nc", "ND": "us_nd", "OH": "us_oh",
    "OK": "us_ok", "OR": "us_or", "PA": "us_pa", "RI": "us_ri", "SC": "us_sc",
    "SD": "us_sd", "TN": "us_tn", "TX": "us_tx", "UT": "us_ut", "VT": "us_vt",
    "VA": "us_va", "WA": "us_wa", "WV": "us_wv", "WI": "us_wi", "WY": "us_wy",
    "DC": "us_dc",
}

# Officer title priority for LLCs (lower index = higher priority).
_OC_TITLE_PRIORITY = (
    "manager", "managing member", "member manager",
    "president", "ceo", "chief executive",
    "member", "director", "owner", "officer",
)


def _lookup_opencorporates(owner_name: str, state: str) -> LookupResult:
    """Search OpenCorporates for officer/agent data across all US states.

    Two-call flow: search (find company_number) → company detail (get officers).
    Free tier: 50 req/day unauthenticated; 200/day with a free OPENCORPORATES_API_TOKEN.
    """
    result = LookupResult(contact_source="opencorporates")
    jurisdiction = _OC_JURISDICTION.get(state)
    if not jurisdiction:
        result.registry_lookup_status = "state_not_supported"
        return result

    try:
        params: dict = {
            "q": owner_name,
            "jurisdiction_code": jurisdiction,
            "per_page": 5,
        }
        if OPENCORPORATES_API_TOKEN:
            params["api_token"] = OPENCORPORATES_API_TOKEN

        search_resp = _get_with_retry(
            "https://api.opencorporates.com/v0.4/companies/search",
            params=params,
        )
        if not search_resp.ok:
            logger.warning("OpenCorporates search HTTP %d for '%s'", search_resp.status_code, owner_name)
            result.registry_lookup_status = "failed"
            return result

        data = search_resp.json()
        companies = data.get("results", {}).get("companies", []) or data.get("companies", [])
        if not companies:
            result.registry_lookup_status = "not_found"
            return result

        # Prefer active companies; fall back to first result
        company: dict = {}
        for entry in companies:
            c = entry.get("company", entry)
            status = (c.get("current_status") or "").lower()
            if status in ("active", "good standing", ""):
                company = c
                break
        if not company:
            company = companies[0].get("company", companies[0])

        company_number = company.get("company_number")
        jcode = company.get("jurisdiction_code") or jurisdiction
        if not company_number:
            result.registry_lookup_status = "not_found"
            return result

        # Fetch company detail to get officers
        detail_params: dict = {}
        if OPENCORPORATES_API_TOKEN:
            detail_params["api_token"] = OPENCORPORATES_API_TOKEN

        detail_resp = _get_with_retry(
            f"https://api.opencorporates.com/v0.4/companies/{jcode}/{company_number}",
            params=detail_params,
        )
        if not detail_resp.ok:
            # Return what search gave us (no officers, but at least we confirmed existence)
            result.registry_lookup_status = "not_found"
            return result

        detail = detail_resp.json().get("results", {}).get("company", {})

        # Registered agent
        agent = detail.get("registered_agent") or {}
        if isinstance(agent, dict):
            result.registered_agent = agent.get("name") or agent.get("agent_name")
        elif isinstance(agent, str) and agent:
            result.registered_agent = agent

        # Best officer match by title priority
        officers = detail.get("officers", [])
        best_name: Optional[str] = None
        best_priority = len(_OC_TITLE_PRIORITY)
        for entry in officers:
            officer = entry.get("officer", entry)
            name = (officer.get("name") or "").strip()
            title = (officer.get("position") or officer.get("title") or "").lower()
            if not name:
                continue
            for i, kw in enumerate(_OC_TITLE_PRIORITY):
                if kw in title and i < best_priority:
                    best_name = name
                    best_priority = i
                    break
        result.managing_member = best_name
        result.entity_formed_date = (
            detail.get("incorporation_date") or company.get("incorporation_date")
        )

        result.phone_missing_reason = "not published"
        result.email_missing_reason = "not published"
        result.registry_lookup_status = (
            "found" if (result.registered_agent or result.managing_member) else "not_found"
        )

    except Exception as exc:
        logger.error("OpenCorporates lookup failed for '%s': %s", owner_name, exc)
        result.registry_lookup_status = "failed"

    return result


# ---------------------------------------------------------------------------
# Stage 2.5 — OpenSOSData (PAID multi-state SOS resolver; opt-in, person only)
# ---------------------------------------------------------------------------

# Officer name/title keys seen in OpenSOSData `officers[]` entries.
_OSD_OFFICER_NAME_KEYS = (
    "name",
    "officerName",
    "fullName",
    "individualName",
    "officer",
)
_OSD_OFFICER_TITLE_KEYS = ("title", "position", "role", "officerType", "type")

# Entity-name suffix/stop tokens dropped before comparing to our owner_name.
_OSD_STOP_TOKENS = {
    "llc",
    "llp",
    "lp",
    "inc",
    "incorporated",
    "corp",
    "corporation",
    "co",
    "company",
    "companies",
    "plc",
    "ltd",
    "limited",
    "liability",
    "partnership",
    "the",
    "of",
    "and",
    "assoc",
    "associates",
    "association",
    "gp",
}


def _osd_tokens(name: Optional[str]) -> set:
    s = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
    return {t for t in s.split() if t and t not in _OSD_STOP_TOKENS}


def _osd_name_match(owner: str, candidate: Optional[str]) -> bool:
    """True when two entity names share their core (non-suffix) tokens.

    Subset match, or Jaccard >= 0.6 on the token sets.
    """
    a, b = _osd_tokens(owner), _osd_tokens(candidate)
    if not a or not b:
        return False
    if a <= b or b <= a:
        return True
    inter, union = len(a & b), len(a | b)
    return union > 0 and inter / union >= 0.6


def _osd_type_match(owner_type: str, entity_type_text: Optional[str]) -> bool:
    """True when the API entity type is consistent with our owner_type.

    Guards against attaching a Corp's agent to an LLC we own (the API's primary
    hit is not always the same legal entity as the parcel owner).
    """
    et = (entity_type_text or "").lower()
    ot = (owner_type or "").lower()
    if ot == "llc":
        return "liability" in et or "llc" in et.split()
    if ot == "lp":
        return "partnership" in et or "lp" in et.split()
    if ot == "corporate":
        return "corp" in et
    return True  # unknown owner_type → don't block on type


def _osd_best_officer(officers) -> Optional[str]:
    """Pick the highest-priority officer name from an OpenSOSData officers list."""
    if not isinstance(officers, list) or not officers:
        return None
    scored: list[tuple[str, int]] = []
    for o in officers:
        if isinstance(o, str) and o.strip():
            scored.append((o.strip(), len(_OC_TITLE_PRIORITY)))
            continue
        if not isinstance(o, dict):
            continue
        name = next(
            (str(o[k]).strip() for k in _OSD_OFFICER_NAME_KEYS if o.get(k)), None
        )
        if not name:
            continue
        title = next(
            (str(o[k]).lower() for k in _OSD_OFFICER_TITLE_KEYS if o.get(k)), ""
        )
        priority = next(
            (i for i, kw in enumerate(_OC_TITLE_PRIORITY) if kw in title),
            len(_OC_TITLE_PRIORITY),
        )
        scored.append((name, priority))
    if not scored:
        return None
    return sorted(scored, key=lambda x: x[1])[0][0]


def _opensosdata_call(entity_name: str, state: str) -> Optional[dict]:
    """One billable POST to OpenSOSData. Returns the parsed body or None.

    Critical billing safeguards:
      - NO retry on a network/read timeout — a timed-out call still bills
        server-side, so retrying would double-charge. Only a 429 (which does not
        bill) is retried once.
      - Updates the module governor from `lookupsRemaining` / `walletBalance` so
        a run stops the instant the account is exhausted.
    """
    global _opensos_remaining_lookups, _opensos_wallet_empty, _opensos_calls_made

    if _opensos_wallet_empty:
        return None
    if _opensos_remaining_lookups is not None and _opensos_remaining_lookups <= 0:
        _opensos_wallet_empty = True
        return None
    if OPENSOSDATA_MAX_CALLS and _opensos_calls_made >= OPENSOSDATA_MAX_CALLS:
        logger.warning(
            "OpenSOSData per-run cap (%d calls) reached — skipping",
            OPENSOSDATA_MAX_CALLS,
        )
        return None

    headers = {"x-api-key": OPENSOSDATA_API_KEY, "Content-Type": "application/json"}
    payload = {"entity_name": entity_name, "state": state}

    for attempt in range(2):  # attempt 2 only runs after a 429 (a 429 does not bill)
        try:
            resp = requests.post(
                OPENSOSDATA_ENDPOINT,
                headers=headers,
                json=payload,
                timeout=OPENSOSDATA_TIMEOUT,
            )
        except requests.RequestException as exc:
            # A read-timeout still bills — count it and do NOT retry.
            _opensos_calls_made += 1
            logger.warning(
                "OpenSOSData network error for '%s' (billed, not retried): %s",
                entity_name,
                exc,
            )
            return None

        if resp.status_code == 429:
            reset = resp.headers.get("RateLimit-Reset", "10")
            wait = min(int(reset) if str(reset).isdigit() else 10, 30)
            logger.warning("OpenSOSData 429 for '%s' — waiting %ds", entity_name, wait)
            time.sleep(wait)
            continue

        _opensos_calls_made += 1
        if resp.status_code != 200:
            logger.warning(
                "OpenSOSData HTTP %d for '%s'", resp.status_code, entity_name
            )
            return None

        try:
            body = resp.json()
        except ValueError:
            logger.warning("OpenSOSData non-JSON response for '%s'", entity_name)
            return None

        remaining = body.get("lookupsRemaining")
        if isinstance(remaining, int):
            _opensos_remaining_lookups = remaining
            if remaining <= 0:
                _opensos_wallet_empty = True
        wallet_raw = str(body.get("walletBalance", "")).strip()
        wallet_num = re.sub(r"[^0-9.]", "", wallet_raw)
        if wallet_raw and wallet_num:
            try:
                if float(wallet_num) <= 0:
                    _opensos_wallet_empty = True
            except ValueError:
                pass

        logger.info(
            "OpenSOSData '%s' → cost=%s remaining=%s wallet=%s",
            entity_name,
            body.get("cost"),
            remaining,
            body.get("walletBalance"),
        )
        return body

    return None


def _lookup_opensosdata(owner_name: str, owner_type: str, state: str) -> LookupResult:
    """Resolve an LLC/LP/corporate owner to agent/member via the paid OpenSOSData API.

    Validates the returned entity against owner_name AND owner_type before accepting
    it. On a wrong-type primary hit, retries once by the exact relatedResults name
    (one extra billable call). Never returns a mismatched entity's data — a missing
    value is preferable to a confidently-wrong one.
    """
    result = LookupResult(contact_source="opensosdata")
    body = _opensosdata_call(owner_name, state)
    if not body or not isinstance(body.get("data"), dict):
        result.registry_lookup_status = "not_found"
        return result

    data = body["data"]
    chosen: Optional[dict] = None

    if _osd_name_match(owner_name, data.get("entityName")) and _osd_type_match(
        owner_type, data.get("entityType")
    ):
        chosen = data
    else:
        # Primary hit is the wrong entity — look for a correct one among related
        # results and re-query it by exact name (one extra billable call).
        for rel in data.get("relatedResults", []) or []:
            if _osd_type_match(owner_type, rel.get("entityType")) and _osd_name_match(
                owner_name, rel.get("entityName")
            ):
                follow = _opensosdata_call(rel.get("entityName", ""), state)
                if follow and isinstance(follow.get("data"), dict):
                    d2 = follow["data"]
                    if _osd_name_match(
                        owner_name, d2.get("entityName")
                    ) and _osd_type_match(owner_type, d2.get("entityType")):
                        chosen = d2
                break

    if not chosen:
        result.registry_lookup_status = "not_found"
        return result

    agent = chosen.get("registeredAgentName")
    result.registered_agent = (
        agent.strip() if isinstance(agent, str) and agent else None
    )
    result.managing_member = _osd_best_officer(chosen.get("officers"))
    result.phone_missing_reason = "not published"
    result.email_missing_reason = "not published"
    result.registry_lookup_status = (
        "found" if (result.registered_agent or result.managing_member) else "not_found"
    )
    return result


# ---------------------------------------------------------------------------
# Stage 3 — Manta business directory (phone fallback, no key required)
# ---------------------------------------------------------------------------

def _lookup_manta(owner_name: str, city: str, state: str) -> LookupResult:
    """Scrape Manta for a business phone number.

    Manta is a free US business directory with no authentication required.
    Only used when earlier stages have not found a phone number.
    """
    result = LookupResult(contact_source="manta")
    try:
        location = f"{city} {state}".strip() if city else state
        search_resp = _get_with_retry(
            "https://www.manta.com/mb/search",
            params={"search": owner_name, "location": location},
        )
        if not search_resp.ok:
            result.registry_lookup_status = "not_found"
            return result

        soup = BeautifulSoup(search_resp.text, "html.parser")
        phone_raw: Optional[str] = None

        # schema.org itemprop (most reliable)
        tel_elem = soup.find(attrs={"itemprop": "telephone"})
        if tel_elem:
            phone_raw = tel_elem.get_text(strip=True)

        if not phone_raw:
            for cls_fragment in ("phone", "tel", "telephone", "phone-number"):
                # bs4 calls the class_ filter once per class STRING on each element
                elem = soup.find(
                    class_=lambda c, f=cls_fragment: bool(c and f in c.lower())
                )
                if elem:
                    phone_raw = elem.get_text(strip=True)
                    break

        if not phone_raw:
            # Regex scan on the first 5 000 chars (avoids matching phone numbers in boilerplate footer)
            phone_match = _PHONE_RE.search(soup.get_text(" ", strip=True)[:5000])
            if phone_match:
                phone_raw = phone_match.group(0)

        result.phone = _normalize_phone(phone_raw)
        result.phone_missing_reason = None if result.phone else "not found in directory"
        result.email_missing_reason = "not published"
        result.registry_lookup_status = "found" if result.phone else "not_found"

    except Exception as exc:
        logger.error("Manta lookup failed for '%s': %s", owner_name, exc)
        result.registry_lookup_status = "failed"

    return result


# ---------------------------------------------------------------------------
# Stage 4 — Google Places (phone; requires GOOGLE_PLACES_API_KEY)
# ---------------------------------------------------------------------------

def _lookup_google_places(owner_name: str, city: str, state: str) -> LookupResult:
    """Look up a business phone number via the Google Places Find Place API.

    Only called when GOOGLE_PLACES_API_KEY is set. Billable: phone/website are
    "Contact Data" fields, priced above the free per-SKU allotment once that's
    used. Returns phone and website; no officer data.

    GOOGLE_PLACES_MAX_CALLS caps how many lookups this stage will touch per
    process — it is the only spend backstop, since this API (unlike
    OpenSOSData) reports no remaining-quota/wallet field to auto-stop on.
    """
    global _google_places_calls_made, _google_places_cap_hit

    result = LookupResult(contact_source="google_places")
    if not GOOGLE_PLACES_API_KEY:
        result.registry_lookup_status = "state_not_supported"  # key absent = skip
        return result

    if GOOGLE_PLACES_MAX_CALLS and _google_places_calls_made >= GOOGLE_PLACES_MAX_CALLS:
        if not _google_places_cap_hit:
            _google_places_cap_hit = True
            logger.warning(
                "Google Places per-run cap (%d lookups) reached — skipping remaining",
                GOOGLE_PLACES_MAX_CALLS,
            )
        result.registry_lookup_status = "state_not_supported"
        return result
    _google_places_calls_made += 1

    try:
        # Find Place only supports basic fields (place_id, name, …) — phone and
        # website are Place Details fields, so this is a two-call flow.
        query = f"{owner_name} {city} {state}".strip()
        resp = _get_with_retry(
            "https://maps.googleapis.com/maps/api/place/findplacefromtext/json",
            params={
                "input": query,
                "inputtype": "textquery",
                "fields": "place_id",
                "key": GOOGLE_PLACES_API_KEY,
            },
        )
        if not resp.ok:
            logger.warning("Google Places HTTP %d for '%s'", resp.status_code, owner_name)
            result.registry_lookup_status = "failed"
            return result

        data = resp.json()
        if data.get("status") not in ("OK", "ZERO_RESULTS"):
            logger.warning("Google Places status '%s' for '%s'", data.get("status"), owner_name)
            result.registry_lookup_status = "failed"
            return result

        candidates = data.get("candidates", [])
        place_id = candidates[0].get("place_id") if candidates else None
        if not place_id:
            result.registry_lookup_status = "not_found"
            return result

        detail_resp = _get_with_retry(
            "https://maps.googleapis.com/maps/api/place/details/json",
            params={
                "place_id": place_id,
                "fields": "formatted_phone_number,international_phone_number,website",
                "key": GOOGLE_PLACES_API_KEY,
            },
        )
        if not detail_resp.ok:
            logger.warning("Google Place Details HTTP %d for '%s'", detail_resp.status_code, owner_name)
            result.registry_lookup_status = "failed"
            return result

        detail_data = detail_resp.json()
        if detail_data.get("status") != "OK":
            logger.warning("Google Place Details status '%s' for '%s'", detail_data.get("status"), owner_name)
            result.registry_lookup_status = "failed"
            return result

        best = detail_data.get("result", {})
        # Prefer international_phone_number (already E.164-ish) over formatted
        raw_phone = best.get("international_phone_number") or best.get("formatted_phone_number")
        result.phone = _normalize_phone(raw_phone)
        result.phone_missing_reason = None if result.phone else "not found in Places"
        result.email_missing_reason = "not published"

        # Capture the business website as a contact form URL candidate
        website = best.get("website")
        if website:
            result.contact_form_url = website

        result.registry_lookup_status = "found" if result.phone else "not_found"

    except Exception as exc:
        logger.error("Google Places lookup failed for '%s': %s", owner_name, exc)
        result.registry_lookup_status = "failed"

    return result


# ---------------------------------------------------------------------------
# Stage 5 — Better Business Bureau (phone fallback, no key required)
# ---------------------------------------------------------------------------

def _lookup_bbb(owner_name: str, city: str, state: str) -> LookupResult:
    """Scrape BBB for a business phone number.

    BBB listings are server-rendered HTML with no authentication required.
    Only used as a last-resort phone fallback.
    """
    result = LookupResult(contact_source="bbb")
    try:
        location = f"{city} {state}".strip() if city else state
        resp = _get_with_retry(
            "https://www.bbb.org/search",
            params={"find_text": owner_name, "find_loc": location},
        )
        if not resp.ok:
            result.registry_lookup_status = "not_found"
            return result

        soup = BeautifulSoup(resp.text, "html.parser")
        phone_raw: Optional[str] = None

        # schema.org markup (most reliable)
        tel_elem = soup.find(attrs={"itemprop": "telephone"})
        if tel_elem:
            phone_raw = tel_elem.get_text(strip=True)

        if not phone_raw:
            for cls_fragment in ("phone", "tel", "telephone"):
                # bs4 calls the class_ filter once per class STRING on each element
                elem = soup.find(
                    class_=lambda c, f=cls_fragment: bool(c and f in c.lower())
                )
                if elem:
                    phone_raw = elem.get_text(strip=True)
                    break

        if not phone_raw:
            # Regex scan on the first 5 000 chars of page text
            phone_match = _PHONE_RE.search(soup.get_text(" ", strip=True)[:5000])
            if phone_match:
                phone_raw = phone_match.group(0)

        result.phone = _normalize_phone(phone_raw)
        result.phone_missing_reason = None if result.phone else "not found in directory"
        result.email_missing_reason = "not published"
        result.registry_lookup_status = "found" if result.phone else "not_found"

    except Exception as exc:
        logger.error("BBB lookup failed for '%s': %s", owner_name, exc)
        result.registry_lookup_status = "failed"

    return result


# ---------------------------------------------------------------------------
# Stage 6 — Claude web search (PAID last-resort contact resolver; opt-in)
# ---------------------------------------------------------------------------

# Trailing single-line JSON object we ask the model to emit, e.g.
#   {"phone": "919-555-1234", "email": null, "linkedin_url": "https://...", "confidence": "medium"}
_CLAUDE_JSON_RE = re.compile(r"\{[^{}]*\}\s*$")


def _lookup_claude_web_search(owner_name: str, city: str, state: str) -> LookupResult:
    """Resolve a missing phone/email/LinkedIn via one Claude API call with the
    built-in web_search server tool.

    Web search is server-executed — Claude issues the searches and reads the
    results inside a single messages.create() call, so there is no client-side
    tool_use loop to run here. We ask the model to end its reply with a single
    JSON object and parse that defensively; any parse failure or missing value
    falls back to not_found rather than surfacing a guess as fact (same
    principle as every other stage in this file).
    """
    global _claude_calls_made, _claude_cap_hit

    result = LookupResult(contact_source="claude_web_search")

    if not (CLAUDE_ENRICHMENT_ENABLED and ANTHROPIC_API_KEY):
        result.registry_lookup_status = "state_not_supported"  # disabled = skip
        return result

    if CLAUDE_ENRICHMENT_MAX_CALLS and _claude_calls_made >= CLAUDE_ENRICHMENT_MAX_CALLS:
        if not _claude_cap_hit:
            _claude_cap_hit = True
            logger.warning(
                "Claude enrichment per-run cap (%d calls) reached — skipping remaining",
                CLAUDE_ENRICHMENT_MAX_CALLS,
            )
        result.registry_lookup_status = "state_not_supported"
        return result

    try:
        import anthropic
    except ImportError:
        logger.warning("anthropic SDK not installed — skipping Claude enrichment stage")
        result.registry_lookup_status = "failed"
        return result

    location = f"{city}, {state}".strip(", ") if (city or state) else "the United States"
    prompt = (
        f"Find current business contact info for the owner/operator of the company "
        f'"{owner_name}" located in or near {location}. I need a phone number, email '
        f"address, and LinkedIn profile URL for the company or its principal (managing "
        f"member, registered agent, or owner). Use web search. Only report details you "
        f"can actually find on a credible page — do not guess or fabricate.\n\n"
        f"End your reply with a single JSON object on its own line, and nothing after it, "
        f'in exactly this shape: {{"phone": <string or null>, "email": <string or null>, '
        f'"linkedin_url": <string or null>, "confidence": "low"|"medium"|"high"}}. '
        f"Use null for anything you could not find."
    )

    _claude_calls_made += 1
    try:
        client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
        message = client.messages.create(
            model=CLAUDE_ENRICHMENT_MODEL,
            max_tokens=1024,
            tools=[{"type": "web_search_20260209", "name": "web_search", "max_uses": 3}],
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as exc:  # network, auth, rate limit, bad model id, etc.
        logger.warning("Claude enrichment call failed for '%s': %s", owner_name, exc)
        result.registry_lookup_status = "failed"
        return result

    # Concatenate all text blocks (web-search responses interleave text with
    # server_tool_use / web_search_tool_result blocks we don't need here).
    text_out = "".join(
        getattr(block, "text", "") for block in message.content
        if getattr(block, "type", None) == "text"
    )

    match = _CLAUDE_JSON_RE.search(text_out.strip())
    if not match:
        result.registry_lookup_status = "not_found"
        return result
    try:
        parsed = json.loads(match.group(0))
    except ValueError:
        result.registry_lookup_status = "not_found"
        return result

    result.phone = _normalize_phone(parsed.get("phone"))
    result.email = _normalize_email(parsed.get("email"))
    linkedin = parsed.get("linkedin_url")
    result.linkedin_url = linkedin if isinstance(linkedin, str) and "linkedin.com" in linkedin.lower() else None

    result.phone_missing_reason = None if result.phone else "not found via web search"
    result.email_missing_reason = None if result.email else "not found via web search"
    result.registry_lookup_status = (
        "found" if (result.phone or result.email or result.linkedin_url) else "not_found"
    )
    return result


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def enrich_owner(owner_name: str, owner_type: str, city: str, state: str) -> LookupResult:
    """Run the enrichment waterfall for one owner name and return what was found.

    Waterfall (each stage runs only when the previous left gaps):
      1.  State registry   — NC / VA / PA dedicated scrapers
      2.  OpenCorporates   — officer/agent data for all 50 states
      2.5 OpenSOSData      — PAID person resolver, opt-in via OPENSOSDATA_ENABLED
      3.  Manta            — phone fallback (free directory, no key)
      4.  Google Places    — phone fallback (best coverage; requires GOOGLE_PLACES_API_KEY)
      5.  BBB              — last-resort phone fallback (free directory, no key)
      6.  Claude web search — PAID last resort, opt-in via CLAUDE_ENRICHMENT_ENABLED;
                             only fires when no phone AND no email were found above

    Returns not_applicable for non-LLC/LP/Corporate owners — there's no
    entity to resolve for a person who already owns in their own name.
    """
    owner_type_lc = (owner_type or "").lower()
    if owner_type_lc not in ("llc", "lp", "corporate"):
        return LookupResult(registry_lookup_status="not_applicable", contact_source="not_applicable")

    if not (owner_name or "").strip():
        return LookupResult(registry_lookup_status="not_applicable", contact_source="not_applicable")

    state = state or ""

    # Stage 1: live state-registry scraper, where one exists for this state
    if state in _STATE_REGISTRY:
        result = _STATE_REGISTRY[state](owner_name)
    else:
        result = LookupResult(registry_lookup_status="state_not_supported", contact_source="state_not_supported")

    # Stage 2: OpenCorporates — fills officer/agent gaps for any state
    if not result.registered_agent and not result.managing_member:
        oc = _lookup_opencorporates(owner_name, state)
        result = _merge_result(result, oc)
        if oc.registered_agent or oc.managing_member:
            result.contact_source = oc.contact_source

    # Stage 2.5: OpenSOSData — PAID last-resort person resolver (opt-in). Only
    # fires when the free stages found no person AND the account has budget left.
    if (
        OPENSOSDATA_ENABLED
        and OPENSOSDATA_API_KEY
        and not result.registered_agent
        and not result.managing_member
    ):
        osd = _lookup_opensosdata(owner_name, owner_type_lc, state)
        result = _merge_result(result, osd)
        if osd.registered_agent or osd.managing_member:
            result.contact_source = osd.contact_source

    # Stage 3: Manta — fills phone gaps (no key required)
    if not result.phone:
        manta = _lookup_manta(owner_name, city or "", state)
        result = _merge_result(result, manta)
        if manta.phone:
            result.contact_source = (
                f"{result.contact_source}+manta" if result.contact_source else "manta"
            )

    # Stage 4: Google Places — better phone coverage when API key is configured
    if not result.phone and GOOGLE_PLACES_API_KEY:
        places = _lookup_google_places(owner_name, city or "", state)
        result = _merge_result(result, places)
        if places.phone:
            result.contact_source = (
                f"{result.contact_source}+google_places" if result.contact_source else "google_places"
            )

    # Stage 5: BBB — last-resort phone fallback
    if not result.phone:
        bbb = _lookup_bbb(owner_name, city or "", state)
        result = _merge_result(result, bbb)
        if bbb.phone:
            result.contact_source = (
                f"{result.contact_source}+bbb" if result.contact_source else "bbb"
            )

    # Stage 6: Claude web search — PAID last-resort (opt-in). Only fires when
    # every free/cheaper stage above has left us with no reachable contact
    # channel at all (no phone AND no email), since it's the most expensive.
    if CLAUDE_ENRICHMENT_ENABLED and ANTHROPIC_API_KEY and not result.phone and not result.email:
        claude = _lookup_claude_web_search(owner_name, city or "", state)
        result = _merge_result(result, claude)
        if claude.phone or claude.email or claude.linkedin_url:
            result.contact_source = (
                f"{result.contact_source}+claude_web_search"
                if result.contact_source else "claude_web_search"
            )

    # Validate through Pydantic before returning — a missing value is
    # preferable to a confidently-wrong one making it back to the extension.
    try:
        record = EnrichRecord(
            registered_agent=result.registered_agent,
            managing_member=result.managing_member,
            phone=result.phone,
            phone_missing_reason=result.phone_missing_reason,
            email=result.email,
            email_missing_reason=result.email_missing_reason,
            contact_form_url=result.contact_form_url,
            linkedin_url=result.linkedin_url,
            registry_lookup_status=result.registry_lookup_status,
            contact_source=result.contact_source,
            entity_formed_date=result.entity_formed_date,
        )
    except ValidationError as exc:
        logger.warning("Pydantic validation failed for owner '%s': %s", owner_name, exc)
        append_validation_errors([{
            "owner_name": owner_name, "state": state, "errors": str(exc),
        }])
        return LookupResult(
            registered_agent=result.registered_agent,
            managing_member=result.managing_member,
            phone=result.phone if (result.phone and re.fullmatch(r"\+1\d{10}", result.phone)) else None,
            phone_missing_reason="validation_error",
            email=None,
            email_missing_reason="validation_error",
            contact_form_url=result.contact_form_url,
            linkedin_url=result.linkedin_url,
            registry_lookup_status="validation_failed",
            contact_source=result.contact_source or "validation_failed",
            entity_formed_date=result.entity_formed_date,
        )

    return LookupResult(
        registered_agent=record.registered_agent,
        managing_member=record.managing_member,
        phone=record.phone,
        phone_missing_reason=record.phone_missing_reason,
        email=record.email,
        email_missing_reason=record.email_missing_reason,
        contact_form_url=record.contact_form_url,
        linkedin_url=record.linkedin_url,
        registry_lookup_status=record.registry_lookup_status,
        contact_source=record.contact_source,
        entity_formed_date=record.entity_formed_date,
    )
