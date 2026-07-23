"""Address → (lat, lng) geocoding via the free OpenStreetMap Nominatim service.

Used by the company import to place pins for rows that ship only a street
address (the common case for a company list). No API key required. Nominatim's
usage policy caps requests at ~1/sec with a descriptive User-Agent, so this
throttles and caches by normalized address to avoid redundant calls.
"""

import logging
import re
import threading
import time

import requests

logger = logging.getLogger(__name__)

# Suite/floor/unit fragments wreck Nominatim's street match ("1676 International
# Dr Fl 10" → no result; "1676 International Dr" → fine). Strip them first.
_UNIT_RE = re.compile(
    r"\b(?:ste|suite|fl|floor|unit|rm|room|bldg|building|apt|apartment|lvl|level|#)\s*#?\s*[\w-]*",
    re.IGNORECASE,
)


def _clean_street(addr: str) -> str:
    if not addr:
        return addr
    s = _UNIT_RE.sub(" ", addr)
    return re.sub(r"\s{2,}", " ", s).strip(" ,")

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "mh-acquisitions/1.0 (CRE leasing tenant finder)"
_MIN_INTERVAL = 1.1  # seconds between requests (Nominatim policy: max ~1/sec)

_lock = threading.Lock()
_last_call = 0.0
_cache: dict[str, tuple[float, float] | None] = {}


def geocode_address(address: str = "", city: str = "", state: str = "", zip_code: str = "") -> tuple[float, float] | None:
    """Return (lat, lng) for the best match, or None if it can't be resolved.

    Results are cached per normalized address string; failures are cached too so
    a bad row isn't retried within the same run.
    """
    address = _clean_street(str(address or ""))
    parts = [p.strip() for p in (address, city, state, zip_code) if p and str(p).strip()]
    if not parts:
        return None
    query = ", ".join(parts)
    key = query.lower()
    if key in _cache:
        return _cache[key]

    # Serialize + throttle so concurrent imports still respect the rate limit.
    with _lock:
        global _last_call
        wait = _MIN_INTERVAL - (time.time() - _last_call)
        if wait > 0:
            time.sleep(wait)
        try:
            r = requests.get(
                NOMINATIM_URL,
                params={"format": "json", "q": query, "limit": 1, "countrycodes": "us"},
                headers={"User-Agent": USER_AGENT},
                timeout=15,
            )
            _last_call = time.time()
            if r.status_code == 200:
                data = r.json()
                if data:
                    result = (float(data[0]["lat"]), float(data[0]["lon"]))
                    _cache[key] = result
                    return result
            else:
                logger.warning("Geocode HTTP %s for %r", r.status_code, query)
        except Exception as exc:  # network error, JSON error, bad coords
            logger.warning("Geocode failed for %r: %s", query, exc)

    _cache[key] = None
    return None
