"""Pair each dated flood with the nearest rainfall reading quoted in the press that day.

Inputs : data/flood_events.csv, data/reported_rainfall.csv
Coords : data/place_coords.csv (location_name,lat,lon,how). Missing names are looked up
         once with OpenStreetMap Nominatim (first name of a "A / B / C" group, bounded to
         Bengaluru) and appended, so the file can be reviewed and corrected by hand.
Output : a table on screen and data/event_reported_rain.csv

A reading's `date` is the day its period ENDS. Periods ending in the morning
("24 h to 8.30 am", "overnight", "between May 18 and 19") cover 08:30 the day before to
08:30 on that date; any other period covers that calendar day. A flood with a known time
must fall inside the window; a flood without a time matches either window touching its day.
"""
from __future__ import annotations

import csv
import json
import re
import time
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
UNDERPASSES = {u["id"]: u for u in json.loads(
    (ROOT / "app" / "data" / "underpasses.json").read_text(encoding="utf-8"))["underpasses"]}
EVENTS = ROOT / "data" / "flood_events.csv"
READINGS = ROOT / "data" / "reported_rainfall.csv"
COORDS = ROOT / "data" / "place_coords.csv"
OUT = ROOT / "data" / "event_reported_rain.csv"
CITY = (12.9716, 77.5946)

# Fixed stations (IMD observatories / airports), not geocoded.
STATIONS = {
    "bengaluru city": (12.9719, 77.5937, "IMD Bengaluru city observatory (approx)"),
    "hal airport": (12.9500, 77.6682, "HAL airport"),
    "kempegowda international airport": (13.1986, 77.7066, "KIA"),
    "gkvk": (13.0780, 77.5770, "GKVK campus (approx)"),
}
OVERNIGHT = re.compile(r"24 ?h to|24 hours|morning|by 8.?30 am|overnight|between \w+ \d+ and \d+|night|to 5.30 am|up to \d+ am|as of \d+:\d+ am", re.I)


def km(a, b):
    from math import asin, cos, radians, sin, sqrt
    dlat, dlon = radians(b[0] - a[0]), radians(b[1] - a[1])
    h = sin(dlat / 2) ** 2 + cos(radians(a[0])) * cos(radians(b[0])) * sin(dlon / 2) ** 2
    return 2 * 6371 * asin(sqrt(h))


def station_key(name: str) -> str | None:
    n = name.lower()
    if "average" in n:
        return None                                   # a city average is not a place
    for k in STATIONS:
        if n.startswith(k):
            return k
    return None


def load_coords() -> dict[str, tuple[float, float, str]]:
    out = {}
    if COORDS.exists():
        with COORDS.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r["lat"]:
                    out[r["location_name"]] = (float(r["lat"]), float(r["lon"]), r["how"])
                else:
                    out[r["location_name"]] = None
    return out


# Other spellings OSM knows (tried only when the printed name isn't found)
ALIASES = {"Sampangiramanagar": "Sampangi Rama Nagar", "Hallenayakanahalli": "Halanayakanahalli",
           "Kottige Palya": "Kottigepalya", "Vidyapitha": "Vidyapeetha",
           "Bandikodagehalli": "Bandikodigehalli", "Dayanandanagar": "Dayananda Nagar"}
SHORT = re.compile(r"one hour|\b[123] ?h\b|evening|\d(\.\d+)? ?pm to \d", re.I)   # ~3 h or less
USABLE_KM = 5.0


def period_class(period: str) -> str:
    if SHORT.search(period):
        return "short (<=3 h)"
    if OVERNIGHT.search(period):
        return "overnight / 24 h"
    if "not stated" in period.lower():
        return "not stated"
    return "same day, partial"


def geocode(name: str):
    import httpx
    q = name.split("/")[0].strip()
    q = ALIASES.get(q, q)
    r = httpx.get("https://nominatim.openstreetmap.org/search", timeout=20,
                  headers={"User-Agent": "underpass-watch-research/1.0"},
                  params={"q": f"{q}, Bengaluru", "format": "json", "limit": 1,
                          "viewbox": "77.35,13.25,77.85,12.75", "bounded": 1})
    r.raise_for_status()
    time.sleep(1.1)                                   # Nominatim usage policy: 1 request/s
    hits = r.json()
    return (float(hits[0]["lat"]), float(hits[0]["lon"]), f"nominatim: {q}") if hits else None


def coords_for(names: set[str]) -> dict:
    coords = load_coords()
    new = []
    for n in sorted(names):
        if n in coords:
            continue
        k = station_key(n)
        if k:
            coords[n] = STATIONS[k]
        elif "unnamed" in n.lower() or "average" in n.lower() or n.lower().startswith("bengaluru"):
            coords[n] = None                          # no usable location
        else:
            coords[n] = geocode(n)
        new.append(n)
    if new:
        with COORDS.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["location_name", "lat", "lon", "how"])
            for n, c in sorted(coords.items()):
                w.writerow([n, *(c if c else ("", "", "no location"))])
    return coords


def main():
    readings = list(csv.DictReader(READINGS.open(encoding="utf-8")))
    events = list(csv.DictReader(EVENTS.open(encoding="utf-8")))
    coords = coords_for({r["location_name"] for r in readings})

    rows = []
    for e in events:
        d = date.fromisoformat(e["date"])
        uid = e["underpass_id"].strip()
        where = (UNDERPASSES[uid]["lat"], UNDERPASSES[uid]["lon"]) if uid else None
        t = e["time_observed_ist"].strip()
        when = datetime.combine(d, dtime.fromisoformat(t)) if t else None
        cands = []
        for r in readings:
            rd = date.fromisoformat(r["date"])
            nextm = bool(OVERNIGHT.search(r["period"]))
            if nextm:
                end = datetime.combine(rd, dtime(8, 30))
                ok = (end - timedelta(days=1) <= when <= end) if when else rd in (d, d + timedelta(days=1))
            else:
                ok = rd == d
            if not ok:
                continue
            c = coords.get(r["location_name"])
            dist = km(where, c[:2]) if (where and c) else None
            cands.append((dist if dist is not None else 999, dist, r, nextm))
        if where:
            cands.sort(key=lambda x: x[0])
        else:                                         # flood not placed: show the day's largest reading
            cands.sort(key=lambda x: -float(x[2]["mm"]))
        best = cands[0] if cands else None
        pc = period_class(best[2]["period"]) if best else ""
        usable = bool(best and best[1] is not None and best[1] <= USABLE_KM and pc.startswith("short"))
        label = uid or "(unmapped) " + e["notes"][:35]
        rows.append({
            "date": e["date"], "underpass": label, "cause": e.get("cause", ""),
            "reading_location": best[2]["location_name"] if best else "",
            "distance_km": "" if not best or best[1] is None else f"{best[1]:.1f}",
            "mm": best[2]["mm"] if best else "", "period": best[2]["period"] if best else "",
            "measured_by": best[2]["measured_by"] if best else "",
            "period_class": pc,
            "usable_for_1h_3h": "yes" if usable else "",
            "max_mm_that_day": max((float(c[2]["mm"]) for c in cands), default=""),
            "source_url": best[2]["source_url"] if best else ""})
    with OUT.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    for r in rows:
        print(f"{r['date']} | {r['underpass'][:28]:28s} | {r['cause']:8s} | "
              f"{r['reading_location'][:26]:26s} | {r['distance_km']:>5s} km | {r['mm']:>6s} mm | "
              f"{r['period_class']:16s} | {r['usable_for_1h_3h']}")
    n = sum(1 for r in rows if r["usable_for_1h_3h"] and r["cause"] == "rain")
    print(f"\nRain-caused events with a usable reading (<= {USABLE_KM} km, period <= ~3 h): {n}")
    print(f"\nWrote {OUT}")


if __name__ == "__main__":
    main()
