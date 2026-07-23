# CoStar Contact Finder

A Chrome extension + small backend that finds the owner contact CoStar is
missing for a building — resolves an LLC owner to the real person behind
it, and/or finds a phone/email/LinkedIn CoStar doesn't have.

## Why this exists

This started as part of `mh-acquisitions`, a full CoStar-rival sourcing
platform (map, scoring, county-wide ingest, underwriting). That turned out
not to be cost-effective: Regrid has no server-side attribute filter at
all, so pulling a whole map radius always costs the same regardless of
what's actually needed out of it — you end up paying for CoStar-equivalent
comp data you don't need. The one piece that survived that critique is
narrower and genuinely useful: **given one building you're already looking
at in CoStar, find the contact CoStar doesn't have.** A single-address
lookup doesn't have the radius-pull cost problem at all — there's no area
to sweep, just the one parcel you already care about — so Regrid and ATTOM
are worth keeping here even though the full sourcing platform wasn't.

## Architecture

```
backend/
├── main.py           # FastAPI app — POST /lookup, GET /vendor-usage
├── database.py        # Minimal: just the vendor_usage spend-guard table
├── vendor_usage.py     # Regrid/ATTOM budget guard (ported as-is)
├── geocode.py          # Address -> lat/lng via OpenStreetMap Nominatim, free (ported as-is)
├── regrid_client.py    # Single-point Regrid lookup (rewritten — see its docstring)
├── attom_client.py     # Single-address ATTOM owner-detail fallback (ported, trimmed)
├── enrich.py           # LLC-owner-to-person waterfall: state registries -> OpenCorporates
│                       #   -> OpenSOSData -> Manta -> Google Places -> BBB (ported, adapted)
├── utils.py            # get_with_retry / classify_owner_type (extracted from a much
│                       #   bigger file in the source project)
├── requirements.txt
└── .env.example

extension/
├── manifest.json       # Manifest V3, popup-only — no content script, no CoStar page access
├── popup.html
├── popup.js            # Calls POST /lookup, renders the result, builds/copies a ZoomInfo prompt
└── popup.css
```

**No property/contact database.** This tool looks up one building at a
time and doesn't track a pipeline of leads over time — the only thing that
needs to persist across restarts is how much of the metered Regrid/ATTOM
budget has been spent, which lives in a tiny `vendor_usage` table.

**Address entry is manual, not auto-read from CoStar's page.** The
extension never touches CoStar's DOM — you type or paste the address in.
This sidesteps any question about CoStar's terms around scraping their
page content entirely.

## What was ported from `mh-acquisitions`, and what changed

| File | Treatment |
|---|---|
| `geocode.py`, `vendor_usage.py` | Copied as-is — confirmed fully standalone, no changes |
| `attom_client.py` | Kept the single-address `fetch_owner_detail()` as-is; dropped the batch-radius wrapper (`attom_fill_missing_owners`), added a budget-guarded single-call wrapper instead |
| `regrid_client.py` | Rewritten. The source project's version paginated through an entire map radius; this one geocodes the address and makes exactly one Regrid call (`limit=1`, ~15m radius) for the one parcel that matters. Dropped everything about pagination/`hit_cap`/per-pull caps — none of it applies to a single-point lookup, and this is exactly what avoids the cost problem the source app ran into |
| `enrich.py` | Adapted from mutating a 50-column `Property` ORM row to a plain functional `enrich_owner(name, type, city, state) -> LookupResult` call. Dropped Stage 0 (a local VA/PA bulk registry cache, which needed a pre-populated cache table this lean tool doesn't have) and `enrich_batch()` (propensity-ordered batch enrichment across a scored table — no such table here). All 5 real waterfall stages (state scrapers, OpenCorporates, OpenSOSData, Manta, Google Places, BBB) are otherwise untouched |
| `database.py` | New, minimal — just the `vendor_usage` table, not the source project's 50-column `Property` model or its 20+ migrations |
| `main.py` | New — one endpoint (`POST /lookup`) instead of the source app's full CRUD/map/scoring/ingest surface |

## Setup

**Backend:**
```bash
cd backend
python3 -m venv venv && source venv/bin/activate   # optional
pip install -r requirements.txt
cp .env.example .env   # then fill in your API keys — see below
uvicorn main:app --reload --port 8000
```

**Extension:**
1. Open `chrome://extensions`
2. Enable Developer mode (top right)
3. "Load unpacked" → select the `extension/` folder
4. Click the extension icon, type in an address, hit Look Up

The backend must be running on `localhost:8000` for the extension to work — that's what `manifest.json`'s `host_permissions` and `popup.js`'s `API_URL` point at for local dev.

## API keys and what they cost

| Key | Needed for | Cost |
|---|---|---|
| `REGRID_API_KEY` | Owner-of-record discovery (primary) | Trial: 2,000 records free, then paid — but a single-point lookup is one record per address, so the economics here are nothing like a radius pull |
| `ATTOM_API_KEY` | Owner-of-record fallback when Regrid has nothing | Billed per call whether or not it finds an owner; ~1,000-call trial |
| `OpenSOSData_API_KEY` + `OPENSOSDATA_ENABLED=1` | Resolving an LLC/corp name to the person behind it, when the free state-registry/OpenCorporates stages come up empty | ~$0.10/lookup in practice (bills even on a timeout/no-match) — off by default, opt in deliberately |
| `GOOGLE_PLACES_API_KEY` (optional) | Phone number fallback | Real pay-as-you-go spend once the free allotment is used — off by default |

The free stages (NC/VA/PA state registry scrapers, OpenCorporates, Manta, BBB) need no keys at all and always run first.

## Known gaps / next steps

- ZoomInfo has no self-serve API — the "Copy ZoomInfo Prompt" button hands you a ready-made prompt to paste into a Claude session with the ZoomInfo MCP tool connected; there's no way to automate that call directly.
- No history of past lookups is kept anywhere. If a call-list / lookup-history feature is wanted later, that would need a real persistence layer added back in — deliberately left out of v1.
- Regrid's/ATTOM's exact plan-tier limits for this account aren't set — check `docs/DATA_SOURCES.md` in the source `mh-acquisitions` repo for what was learned about their pricing/behavior before assuming defaults in `.env.example` are right for your plan.
