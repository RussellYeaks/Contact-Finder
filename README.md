# CoStar Contact Finder

A Chrome extension + small backend that finds the owner contact CoStar is
missing for a building — resolves an LLC owner to the real person behind
it, and/or finds a phone/email/LinkedIn CoStar doesn't have — and rates the
building's **propensity to sell** so you can prioritize which owners to
approach. Scored buildings are saved to a small acquisition pipeline you can
sort and compare.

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
├── main.py           # FastAPI app — POST /lookup, GET /pipeline, DELETE /pipeline/{id}, GET /vendor-usage
├── database.py        # vendor_usage spend-guard table + acquisition_target pipeline table
├── vendor_usage.py     # Regrid/ATTOM budget guard (ported as-is)
├── geocode.py          # Address -> lat/lng via OpenStreetMap Nominatim, free (ported as-is)
├── regrid_client.py    # Single-point Regrid lookup (rewritten — see its docstring)
├── attom_client.py     # Single-address ATTOM owner-detail fallback (ported, trimmed)
├── enrich.py           # LLC-owner-to-person waterfall: state registries -> OpenCorporates
│                       #   -> OpenSOSData -> Manta -> Google Places -> BBB -> Claude web search
├── propensity.py       # Rule-based propensity-to-sell scorer (new; deterministic, explainable)
├── utils.py            # get_with_retry / classify_owner_type (extracted from a much
│                       #   bigger file in the source project)
├── requirements.txt
└── .env.example

extension/
├── manifest.json       # Manifest V3, popup-only — no content script, no CoStar page access
├── popup.html / popup.js / popup.css        # lookup form, score badge, ZoomInfo prompt
└── pipeline.html / pipeline.js / pipeline.css  # full-tab sortable leaderboard of scored buildings
```

**A small acquisition pipeline table now persists.** The original design was
stateless per lookup — the only thing kept across restarts was the metered
Regrid/ATTOM spend guard (`vendor_usage`). That changed with propensity
scoring: comparing buildings against each other is the whole point of a
score, so an `acquisition_target` table now persists each scored building
(owner/contact fields, the score + its factor breakdown, and the manual
signals it was computed from), keyed by normalized address so re-looking-up
a building updates its row rather than duplicating it. This is a deliberate,
scoped departure from the original "no property database" decision — not a
return to the source project's 50-column `Property` model.

**Address entry is manual, not auto-read from CoStar's page.** The
extension never touches CoStar's DOM — you type or paste the address in.
This sidesteps any question about CoStar's terms around scraping their
page content entirely. The propensity signals (vacancy %, days on market,
asking-vs-market, distress flags) are entered the same way, for the same
reason — the score uses whatever you fill in plus the ownership signals the
backend fetches on its own (tenure, absentee status, owner type).

## What was ported from `mh-acquisitions`, and what changed

| File | Treatment |
|---|---|
| `geocode.py`, `vendor_usage.py` | Copied as-is — confirmed fully standalone, no changes |
| `attom_client.py` | Kept the single-address `fetch_owner_detail()` as-is; dropped the batch-radius wrapper (`attom_fill_missing_owners`), added a budget-guarded single-call wrapper instead |
| `regrid_client.py` | Rewritten. The source project's version paginated through an entire map radius; this one geocodes the address and makes exactly one Regrid call (`limit=1`, ~15m radius) for the one parcel that matters. Dropped everything about pagination/`hit_cap`/per-pull caps — none of it applies to a single-point lookup, and this is exactly what avoids the cost problem the source app ran into |
| `enrich.py` | Adapted from mutating a 50-column `Property` ORM row to a plain functional `enrich_owner(name, type, city, state) -> LookupResult` call. Dropped Stage 0 (a local VA/PA bulk registry cache) and `enrich_batch()`. The ported waterfall stages (state scrapers, OpenCorporates, OpenSOSData, Manta, Google Places, BBB) are untouched; a new opt-in **Stage 6 (Claude web search)** was added as a paid last resort |
| `database.py` | Ported the `vendor_usage` table as-is; **added an `acquisition_target` pipeline table** for propensity scoring (see "A small acquisition pipeline table now persists" above) — still nothing like the source project's 50-column `Property` model or its 20+ migrations |
| `main.py` | New. Now `POST /lookup` plus `GET /pipeline` and `DELETE /pipeline/{id}` — still far short of the source app's full CRUD/map/scoring/ingest surface |
| `propensity.py` | New — a small rule-based scorer. No source-project equivalent (the source app's scoring lived in an ingest pipeline over a county-wide table) |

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
| `ANTHROPIC_API_KEY` + `CLAUDE_ENRICHMENT_ENABLED=1` | Last-resort phone/email/LinkedIn resolution via one Claude API call with the built-in web-search tool, when every cheaper stage came up empty | Metered Claude API request + a per-search fee — order of a few cents per lookup at the default `claude-sonnet-5`. Off by default; `CLAUDE_ENRICHMENT_MAX_CALLS` caps per-process spend |

The free stages (NC/VA/PA state registry scrapers, OpenCorporates, Manta, BBB) need no keys at all and always run first.

## Propensity to sell

Every lookup returns a 0–100 propensity-to-sell score and a plain-language
label (Low / Medium / High / Very High), computed in `propensity.py` from a
deterministic weighted formula (no LLM judgment — the same inputs always
give the same score, and the response includes a factor-by-factor breakdown
so you can see *why*). Factors: ownership tenure (25), absentee ownership
(15), owner type (10), market signals (25 — vacancy, days on market,
asking-vs-market, relistings), and distress signals (25 — tax delinquency,
code violations, notes). Auto-fetched signals come from the Regrid/ATTOM/
OpenCorporates data already gathered; the rest are typed in from CoStar.
Scored buildings are saved and rankable via **View acquisition pipeline** in
the popup (a full-tab leaderboard backed by `GET /pipeline`).

## Known gaps / next steps

- ZoomInfo has no self-serve API — the "Copy ZoomInfo Prompt" button hands you a ready-made prompt to paste into a Claude session with the ZoomInfo MCP tool connected; there's no way to automate that call directly. (The opt-in Claude web-search stage is a *separate*, automatable path — it uses public web search, not ZoomInfo's data.)
- The propensity weights are a first-pass heuristic — tune the point values in `propensity.py` against your own closed-deal history once you have some.
- Distress signals (tax delinquency, code violations) and market signals are manual because no cheap data source exposes them per-parcel (confirmed for ATTOM's standard property API); a future integration could automate some of these.
- Regrid's/ATTOM's exact plan-tier limits for this account aren't set — verify against your vendor dashboards before assuming the defaults in `.env.example` are right for your plan.
