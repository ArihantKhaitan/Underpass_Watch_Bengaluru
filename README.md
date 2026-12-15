# Underpass Watch · Bengaluru

Early warning for flood-prone underpasses: a live map that turns each underpass
green / amber / red from nearby rainfall plus citizen reports.

**Live:** https://underpass-watch-bengaluru.vercel.app  (not an official warning)

## Run it (Windows, PowerShell)

```powershell
cd Underpass_Watch_Bengaluru
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# Demo mode: simulated storm, works offline, map changes every few minutes
$env:RAIN_SOURCE="demo"; uvicorn app.main:app --reload

# Live mode: real 15-min rainfall from Open-Meteo
$env:RAIN_SOURCE="openmeteo"; uvicorn app.main:app --reload
```
Open http://127.0.0.1:8000 . Run tests with `python -m pytest`.

## Deployment (Vercel + Supabase)

- **Vercel** runs `app/main.py` as a Python function. It deploys from GitHub on every
  push to `main`. `vercel.json` keeps tests, scripts and `data/raw/` out of the bundle.
- **Supabase** (project `underpass-watch`) stores citizen reports, because a Vercel
  function can't keep a local SQLite file. The schema is in
  `supabase/migrations/001_reports.sql`. The table is closed to the API (RLS on,
  no policies), so the app reaches it only through four functions: add a report
  (10-minute cooldown per reporter), recent reports, counts, and a token-checked export.
  Only the publishable key is used. Supabase's advisor warns that those functions can
  be called by anyone with that key. That is by design: they are the only way in, and
  none of them exposes reporter identity.
- Reporter addresses are never stored. The app keeps `sha256(CLIENT_SALT + address)`.
- If Supabase is unreachable, `/api/status` still serves rain-based levels and reports
  the problem in `reports_error`.

Environment variables (set in Vercel; for local use, copy them into `.env.local`,
which is gitignored):

| Variable | Purpose |
|---|---|
| `RAIN_SOURCE` | `openmeteo` (live) or `demo` |
| `SUPABASE_URL`, `SUPABASE_KEY` | Supabase project URL and publishable key. If unset, reports go to local SQLite. |
| `ADMIN_TOKEN` | unlocks `/api/reports.csv`. Supabase stores only its sha256. |
| `CLIENT_SALT` | salt for reporter hashes |

To rotate the admin token: set a new `ADMIN_TOKEN` in Vercel, then run
`update public.uw_admin set token_sha256 = encode(extensions.digest('<new token>','sha256'),'hex');`
in the Supabase SQL editor.

## How the status works (`app/risk.py`)

| Signal | Effect |
|---|---|
| Rain in last 1 h >= `red_1h`, or last 3 h >= `red_3h` | **red** |
| Rain in last 1 h >= `amber_1h`, or now + next-hour forecast would cross `red_1h` | **amber** |
| 2+ fresh "flooded" reports (last 90 min, weighted by age) | **red** even with no rain (blocked drains) |
| 1 fresh "flooded" report | **amber** |
| "Looks clear" reports | shown, but **never lower** a rain-based warning |

### Thresholds in use (all defaults; none calibrated yet)

| Sensitivity | Spots | amber (1 h) | red (1 h) | red (3 h) |
|---|---|---|---|---|
| severe ("Floods repeatedly") | 11 | 10 mm | 22 mm | 40 mm |
| moderate ("Has flooded before") | 19 | 15 mm | 30 mm | 50 mm |
| unknown ("No flood history yet") | 147 | 15 mm | 30 mm | 50 mm |

These are hand-set starting values in `app/config.py`, **not** fitted to data. Every
popup says which set it uses ("city default, severe spot" or "calibrated for this spot").
Per-spot overrides would go in `app/data/calibrated_thresholds.json` (none written). See
"Known limits" for why. The two clean gauge readings found so far fit the severe
defaults: KR Circle flooded after 24.7 mm in one hour (21 May 2023, red at 22 mm), and
after about 77 mm in a 1.5-hour downpour nearby (29 Apr 2026).

How a spot's sensitivity is set (`apply_evidence` in `scripts/fetch_underpasses.py`;
it only ever raises a level):
- **severe**: hand-curated as severe; 3+ dated floods; or within the buffer of a BBMP
  2020 "severely vulnerable" point AND within 300 m of it.
- **moderate**: hand-curated as moderate; 1-2 dated floods; within the buffer of a
  "moderately vulnerable" point; or a severe point's buffer beyond 300 m.
- **unknown**: everything else.

The reasons are kept per spot in `sensitivity_reasons`.

## Project layout

```
app/
  main.py                    API + serves the map
  risk.py                    green/amber/red rules
  rain.py                    rain sources: Open-Meteo (live, batched 50 cells/request), Demo, Varuna Mitra (stub)
  reports.py                 citizen reports in SQLite (10-min cooldown per person)
  history.py                 loads data/flood_events.csv for popups and /api/history
  config.py                  thresholds and settings
  data/underpasses.json      every vehicle underpass from OSM (generated, don't hand-edit)
  data/underpasses_curated.json  the 20 hand-made entries (edit this one)
  static/index.html          Leaflet map (markercluster, search, filters, watchlist)
scripts/
  fetch_underpasses.py       rebuilds underpasses.json from OpenStreetMap + evidence
  extract_bbmp.py            BBMP 2020 vulnerable-points PDF -> data/raw/bbmp_vulnerable_points.csv
  calibrate.py               archive (or --rain-csv gauge) rain at each dated flood
  match_rainfall.py          pairs each flood with the nearest gauge reading quoted in the press
data/
  flood_events.csv           48 dated floods with source links and cause (rain/drainage)
  reported_rainfall.csv      83 measured readings quoted in sources (IMD, KSNDMC, UAS-GKVK, other)
  event_reported_rain.csv    output of match_rainfall.py
  event_rainfall.csv         output of calibrate.py (Open-Meteo archive; a record only)
  place_coords.csv           where each reading's place is (geocoded; review by hand)
docs/KSNDMC_DATA_REQUEST.md  letter asking KSNDMC for gauge and drain-sensor data
tests/
```

### API

| Endpoint | What |
|---|---|
| `GET /api/status` | every underpass with level, reasons, rain (1 h / 3 h / next 1 h), thresholds and their source, flood history |
| `GET /api/underpasses` | the static list with flood history |
| `GET /api/history/{id}` | one underpass: sensitivity reasons, thresholds, dated floods, citizen reports in the last 30 days |
| `POST /api/reports` | `{"underpass_id": ..., "status": "flooded" \| "clear"}` |
| `GET /api/reports.csv` | admin export of citizen reports. Off unless `ADMIN_TOKEN` is set; send it as `?token=` or an `X-Admin-Token` header. Client addresses are exported only as a salted hash. |

### The map

- Markers cluster. A cluster takes the colour of the worst spot inside it, so a red
  underpass is never hidden in a green bubble.
- Search by name, plus filters: red/amber only, road/railway, has flood history, starred.
- "Near me" sorts the list by distance.
- Star a spot to watch it. Stars are kept in the browser (localStorage). The browser
  asks for notification permission when the first spot is starred, and then notifies
  you when a starred spot turns amber or red (only while the page is open).
- Link straight to a spot with `/#u=<id>`, e.g. `/#u=kr-circle`.
- On phones the list is a bottom sheet: tap the handle to open it.

## Underpass list (`scripts/fetch_underpasses.py`)

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-data.txt   # shapely, pyosmium
.venv\Scripts\python.exe scripts\fetch_underpasses.py
```
It asks Overpass (4 servers, with retries) for every road tunnel and every road
passing under a railway bridge in the Bengaluru bbox; if all servers fail it downloads
the Karnataka `.osm.pbf` and filters it locally. Raw data goes to `data/raw/`.
Re-run offline with `--raw data\raw\osm_underpasses.json`; preview with `--dry-run`.

- Counted: roads tagged `tunnel=*`, roads with a negative `layer` that a road or
  railway actually crosses over, and each place a road crosses under a `railway=rail`
  bridge (an RUB). Spots closer than 80 m (dual carriageways) are merged.
- Left out: metro viaducts, roads at grade under flyovers, footways/paths/cycleways,
  building passages, private roads and parking ramps.
- The hand-curated entries are matched by distance (400 m) and keep their id,
  name, sensitivity and history, taking the OSM coordinates. All others get
  sensitivity `unknown` (moderate thresholds, shown as "No flood history yet").
- `data/raw/untagged_rail_crossings.csv` lists road x rail crossings OSM doesn't tag
  as over- or underbridge. Check them; fixing the tags in OSM brings them in.

## Data, in numbers (December 2026)

- **177 underpasses** (87 road, 90 railway) from OpenStreetMap, including the 20
  hand-curated ones. 10 curated entries had no OSM match within reach and are marked
  `"coords": "approximate"`.
- **48 dated floods**, 2017-2026, each with a working source link
  (`data/flood_events.csv`). 29 are matched to 15 underpasses; 19 name a place that
  isn't matched yet. 46 are blamed on rain and 2 on drainage: Kodigehalli 2019 (built
  without a stormwater drain) and Croma RUB 2023 (BBMP drainage failure). Drainage
  floods stay in the history but are kept out of threshold work.
- **BBMP 2020 vulnerable points**: 209 extracted (58 severe, 151 moderate). 15 were
  left out for missing or garbled coordinates or buffers.
- **83 measured rainfall readings** quoted in sources (`data/reported_rainfall.csv`):
  15 from IMD, 12 from KSNDMC, 56 from other or unnamed gauges, including the UAS-GKVK
  agromet tables. Only **2** rain-caused floods have a reading within 5 km covering
  3 h or less, against the 10 needed before proposing thresholds.

## Next steps, in order

1. **Send the KSNDMC letter** (`docs/KSNDMC_DATA_REQUEST.md`). 15-minute gauge history
   is what calibration needs. With it, run
   `python scripts/calibrate.py --rain-csv gauges.csv`, review the output, then
   add `--write`.
2. **Check the curated entries marked `"coords": "approximate"`** in
   `underpasses.json`. Fix them in `underpasses_curated.json` or in OSM.
3. **Match the 19 unmatched floods** to underpass ids, and keep adding new ones
   (Bengaluru Traffic Police posts on X, ASTraM alerts, news).
4. **Review `data/place_coords.csv`**. Its places were geocoded automatically.
5. **Server-side alerts** (push / WhatsApp / Telegram) so watchers are told even with
   the page closed.
6. **Deploy** before pre-monsoon showers (April-May).

## Known limits

- Open-Meteo is a weather model, not a gauge; it smooths local cloudbursts.
- Rain is a proxy. A blocked drain can flood an underpass in light rain, which is
  why citizen reports can raise the level on their own.
- **Why the Open-Meteo archive isn't used for thresholds.** `scripts/calibrate.py`
  looked up archive rain for all 48 dated floods (`data/event_rainfall.csv`, kept as
  a record). The archive is hourly and spread over cells of roughly 10-25 km, so it
  under-reads local cloudbursts badly. It shows 1.1 mm in the hour before the
  KR Circle drowning (21 May 2023). For 12 floods it shows 0 mm in the 3 h before,
  including 12 June 2023, when KSNDMC gauges measured 86-93 mm at Marathahalli and
  Varthur. Its lower quartile was 0 mm, so thresholds built on it would turn every
  shower red. The built-in defaults stay in place until gauge data (KSNDMC) is
  available.
- **Rain on the map is model rain, not gauges.** Open-Meteo's 15-minute model is the
  only free live feed. Like the archive, it will miss some cloudbursts, so a
  green spot can still flood. Citizen reports are the backstop.
- **OSM completeness.** The list holds only what OpenStreetMap maps and tags.
  Some well-known underpasses (e.g. Hoodi) aren't tagged, and some road x rail
  crossings have no bridge tags (`data/raw/untagged_rail_crossings.csv`).
- **The flood history is news-based.** It favours well-known spots and recent years.
  Many reports give no clock time, and several big outlets block automated reading,
  so their reports are missing.
- **BBMP's list dates from 2020.** Some points have since been fixed and others are
  new. Buffers can be up to 850 m wide, hence the 300 m rule for "severe".
- **The thresholds are defaults, not calibrated** (see above).
- **This is not an official warning system.** It is a community tool. Follow
  Bengaluru Traffic Police and BBMP instructions.
