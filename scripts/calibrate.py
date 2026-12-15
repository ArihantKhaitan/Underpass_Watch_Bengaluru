"""Learn each underpass's flood tipping point from past flood events.

1. Fill data/flood_events.csv (copy flood_events_template.csv). One row per time an
   underpass was reported flooded: traffic-police posts, ASTraM alerts, news.
   underpass_id must match app/data/underpasses.json.
2. Run:  python scripts/calibrate.py            (fetches past rainfall from Open-Meteo)
   or:   python scripts/calibrate.py --rain-csv my_gauge_data.csv
         (columns: underpass_id,timestamp_ist,precip_mm  -- e.g. KSNDMC data once you get it)
3. Review data/event_rainfall.csv, then add --write to save thresholds the app will use.

Caveat: Open-Meteo's archive is hourly reanalysis on a coarse grid, so it will
UNDER-estimate local cloudbursts. Treat its thresholds as a first pass; replace
with KSNDMC 15-minute gauge data as soon as you can get it.
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UNDERPASSES = {u["id"]: u for u in json.loads(
    (ROOT / "app" / "data" / "underpasses.json").read_text())["underpasses"]}
ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
MIN_EVENTS = 3
CITY_CENTRE = (12.9716, 77.5946)   # for events whose underpass isn't matched yet (archive grid ~10-25 km)


def load_events(path: Path) -> list[dict]:
    events = []
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if "EXAMPLE" in (row.get("notes") or "").upper():
                continue
            uid = row["underpass_id"].strip()
            if uid and uid not in UNDERPASSES:
                print(f"  skip: unknown underpass_id '{uid}'")
                continue
            # blank id: kept for the city-wide default, located at CITY_CENTRE
            # blank time: rain is taken from the wettest window of that day (see rain_for)
            row["day"] = datetime.strptime(row["date"].strip(), "%Y-%m-%d")
            t = row["time_observed_ist"].strip()
            row["observed"] = datetime.strptime(f"{row['date'].strip()} {t}", "%Y-%m-%d %H:%M") if t else None
            events.append(row)
    return events


def rain_before(hourly: dict[datetime, float], observed: datetime, hours: int) -> float:
    """Rain in the `hours` hourly bins up to and including the observation hour."""
    end = observed.replace(minute=0, second=0)
    return round(sum(hourly.get(end - timedelta(hours=h), 0.0) for h in range(hours)), 1)


def wettest(hourly: dict[datetime, float], day: datetime, hours: int) -> float:
    """Largest `hours`-hour total ending on `day` -- used when the report gives no time."""
    ends = [day.replace(hour=h) for h in range(24)]
    return max(rain_before(hourly, e, hours) for e in ends)


def rain_for(hourly: dict[datetime, float], e: dict) -> tuple[float, float]:
    if e["observed"] is not None:
        return rain_before(hourly, e["observed"], 1), rain_before(hourly, e["observed"], 3)
    return wettest(hourly, e["day"], 1), wettest(hourly, e["day"], 3)


_CACHE: dict = {}


def fetch_open_meteo(lat: float, lon: float, day: datetime) -> dict[datetime, float]:
    import httpx
    key = (round(lat, 2), round(lon, 2), day.date())
    if key in _CACHE:
        return _CACHE[key]
    start = (day - timedelta(days=1)).strftime("%Y-%m-%d")
    r = httpx.get(ARCHIVE_URL, headers={"User-Agent": "underpass-watch-calibration/1.0"}, params={
        "latitude": lat, "longitude": lon, "start_date": start,
        "end_date": day.strftime("%Y-%m-%d"), "hourly": "precipitation",
        "timezone": "Asia/Kolkata"}, timeout=30)
    r.raise_for_status()
    h = r.json()["hourly"]
    _CACHE[key] = {datetime.fromisoformat(t): (v or 0.0) for t, v in zip(h["time"], h["precipitation"])}
    return _CACHE[key]


def load_rain_csv(path: Path) -> dict[str, dict[datetime, float]]:
    """Aggregates any finer data (e.g. 15-min) into hourly bins."""
    out: dict[str, dict[datetime, float]] = defaultdict(lambda: defaultdict(float))
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            ts = datetime.fromisoformat(row["timestamp_ist"].strip())
            out[row["underpass_id"].strip()][ts.replace(minute=0, second=0)] += float(row["precip_mm"])
    return out


def suggest(values: list[float]) -> float:
    """Lower quartile: floods happened at or above this in ~75% of events."""
    v = sorted(values)
    return round(statistics.quantiles(v, n=4)[0] if len(v) >= 4 else v[0], 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--events", default=str(ROOT / "data" / "flood_events.csv"))
    ap.add_argument("--rain-csv", help="your own rainfall data instead of Open-Meteo")
    ap.add_argument("--write", action="store_true", help="save thresholds for the app")
    args = ap.parse_args()

    events = load_events(Path(args.events))
    if not events:
        raise SystemExit("No usable events. Copy data/flood_events_template.csv to "
                         "data/flood_events.csv and add real rows.")
    own = load_rain_csv(Path(args.rain_csv)) if args.rain_csv else None

    rows, per_up = [], defaultdict(lambda: {"1h": [], "3h": []})
    all_1h, all_3h = [], []
    for e in sorted(events, key=lambda e: e["day"]):
        uid = e["underpass_id"].strip()
        if uid:
            lat, lon, where = UNDERPASSES[uid]["lat"], UNDERPASSES[uid]["lon"], uid
        else:
            lat, lon = CITY_CENTRE
            where = "(unmapped) " + (e.get("notes") or "")[:40]
        if own is not None:
            hourly = own.get(uid, {})
        else:
            hourly = fetch_open_meteo(lat, lon, e["day"])
        r1, r3 = rain_for(hourly, e)
        cause = (e.get("cause") or "unknown").strip()
        if cause == "drainage":                   # not a rain threshold: shown, never used
            print(f"  {e['day']:%Y-%m-%d} {where[:52]:52s} skipped for thresholds (cause: drainage)")
        else:
            all_1h.append(r1); all_3h.append(r3)
            if uid:
                per_up[uid]["1h"].append(r1); per_up[uid]["3h"].append(r3)
        when = e["observed"].strftime("%H:%M") if e["observed"] else "wettest"
        approx = "approx" if "approx" in (e.get("notes") or "").lower() else ""
        rows.append({"underpass_id": uid, "date": e["day"].strftime("%Y-%m-%d"), "time_used": when,
                     "time_note": approx, "location": "underpass" if uid else "city centre", "cause": cause,
                     "rain_1h_mm": r1, "rain_3h_mm": r3, "source_url": e.get("source_url", "")})
        print(f"  {e['day']:%Y-%m-%d} {when:7s} {approx:6s} {where[:52]:52s} 1h={r1:5.1f}  3h={r3:5.1f}")

    out_csv = ROOT / "data" / "event_rainfall.csv"
    with out_csv.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"\nWrote {out_csv}")

    def pct(v, q):
        return round(statistics.quantiles(sorted(v), n=4)[q], 1) if len(v) >= 4 else None
    print(f"\nAll {len(all_1h)} events -- 1h: LQ {pct(all_1h,0)}  median {pct(all_1h,1)}  UQ {pct(all_1h,2)}"
          f" | 3h: LQ {pct(all_3h,0)}  median {pct(all_3h,1)}  UQ {pct(all_3h,2)}")
    print(f"  events with 0 mm in the 3 h before: {sum(1 for v in all_3h if v == 0)}")
    d1, d3 = max(suggest(all_1h), 5.0), max(suggest(all_3h), suggest(all_1h), 5.0)
    default = {"red_1h": d1, "red_3h": d3, "amber_1h": round(d1 * 0.6, 1)}
    print(f"  proposed city-wide default: {default}")

    calibrated = {"_default": default}
    for uid, v in sorted(per_up.items()):
        if len(v["1h"]) < MIN_EVENTS:
            continue
        red_1h = max(suggest(v["1h"]), 5.0)       # floor stops a zero-rain blockage event
        red_3h = max(suggest(v["3h"]), red_1h)    # from making the spot permanently red
        calibrated[uid] = {"red_1h": red_1h, "red_3h": red_3h, "amber_1h": round(red_1h * 0.6, 1)}
        print(f"  {uid} ({len(v['1h'])} events): {calibrated[uid]}  1h={v['1h']} 3h={v['3h']}")

    if args.write:
        path = ROOT / "app" / "data" / "calibrated_thresholds.json"
        path.write_text(json.dumps(calibrated, indent=2))
        print(f"\nSaved {path} -- restart the app to use it.")
    else:
        print("\nDry run. Add --write to save these thresholds.")


if __name__ == "__main__":
    main()
