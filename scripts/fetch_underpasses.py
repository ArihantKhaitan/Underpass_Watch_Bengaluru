"""Build app/data/underpasses.json from OpenStreetMap: every vehicle underpass in Bengaluru.

What counts as an underpass here
  * road tunnels: vehicle roads tagged tunnel=* (not "no") or with a negative layer
  * railway underbridges (RUBs): a vehicle road passing under a railway=rail bridge;
    each place a road geometrically crosses a rail bridge is one RUB
Left out: metro / light-rail viaducts (not railway=rail), roads at grade under a
flyover, footways / paths / cycleways, building passages, parking ramps, private roads.

Data comes from Overpass (several servers, with retries). If every server fails it
falls back to the Karnataka .osm.pbf extract, filtered locally with pyosmium.

The 20 hand-curated underpasses live in app/data/underpasses_curated.json. They are
matched to OSM by distance: they keep their id, name, sensitivity and known_for, and
take the OSM coordinates. Everything else gets sensitivity "unknown".

Usage (from the project root):
  .venv\\Scripts\\python.exe -m pip install -r requirements-data.txt
  .venv\\Scripts\\python.exe scripts\\fetch_underpasses.py              # Overpass, then PBF fallback
  .venv\\Scripts\\python.exe scripts\\fetch_underpasses.py --raw data\\raw\\osm_underpasses.json   # re-run offline
  .venv\\Scripts\\python.exe scripts\\fetch_underpasses.py --source pbf
  add --dry-run to print the result without writing underpasses.json
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx
from shapely import STRtree
from shapely.geometry import LineString, MultiLineString, Point
from shapely.ops import linemerge, unary_union

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw"
RAW_OVERPASS = RAW_DIR / "osm_underpasses.json"
RAW_PBF_SUBSET = RAW_DIR / "osm_underpasses_from_pbf.json"
CURATED = ROOT / "app" / "data" / "underpasses_curated.json"
OUT = ROOT / "app" / "data" / "underpasses.json"
REVIEW_CSV = RAW_DIR / "untagged_rail_crossings.csv"
BBMP_CSV = RAW_DIR / "bbmp_vulnerable_points.csv"      # from scripts/extract_bbmp.py
EVENTS_CSV = ROOT / "data" / "flood_events.csv"
SEVERE_EVENTS = 3                                     # this many dated floods -> severe
BBMP_SEVERE_MAX_M = 300                               # a BBMP buffer alone makes a spot severe only this close

BBOX = (12.80, 77.38, 13.25, 77.85)  # south, west, north, east

OVERPASS_SERVERS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
PBF_URLS = [
    "https://download.openstreetmap.fr/extracts/asia/india/karnataka-latest.osm.pbf",
    "https://download.geofabrik.de/asia/india/southern-zone-latest.osm.pbf",
]
USER_AGENT = "UnderpassWatch-fetch/1.0 (flood early-warning research script)"

VEHICLE_RE = re.compile(r"^(motorway|trunk|primary|secondary|tertiary|unclassified|residential"
                        r"|road|living_street|service)(_link)?$")
SKIP_SERVICE = {"parking_aisle", "driveway", "drive-through", "parking"}
SKIP_TUNNEL = {"no", "building_passage", "culvert"}
SELF_NAMED = re.compile(r"under ?pass|under ?bridge|tunnel|subway|\bR\.?U\.?B\b", re.I)

NEAR_RAIL_M = 25        # roads this close to a rail bridge are checked for a crossing
RAIL_EXTEND_M = 10      # rail bridge ways often stop a few metres short of the road
DEDUPE_M = 80           # dual carriageways / split ways closer than this are one underpass
NAME_SEARCH_M = 250     # unnamed roads borrow the nearest named road within this distance
CURATED_MATCH_M = 400   # hand-placed coordinates were only +-150 m, allow some slack
MIN_TUNNEL_M = 8

HW = "motorway|trunk|primary|secondary|tertiary|unclassified|residential|road|living_street|service"
QUERY = f"""
[out:json][timeout:300][bbox:{BBOX[0]},{BBOX[1]},{BBOX[2]},{BBOX[3]}];
way["highway"~"^({HW})(_link)?$"]->.hw;
way.hw["tunnel"]["tunnel"!="no"]->.tun;
way.hw["layer"~"^-"]->.neg;
way["railway"="rail"]->.rail;
way.rail["bridge"]["bridge"!="no"]->.rb;
way.hw(around.rb:{NEAR_RAIL_M})->.near;
way.hw(around.rail:1)->.xr;
way.hw["bridge"]["bridge"!="no"]->.hwb;
(.tun; .neg;)->.cand;
way.hw(around.neg:3)->.over;
way["highway"]["name"](around.cand:{NAME_SEARCH_M})->.n1;
way["highway"]["name"](around.rb:{NAME_SEARCH_M})->.n2;
(.tun; .neg; .rail; .near; .xr; .hwb; .over; .n1; .n2;);
out geom qt;
"""
# Sets: tun/neg = candidate sunken roads; rail = all main-line track (metro is railway=subway
# or light_rail, so it is never in here); rb = rail bridges; near = roads by rail bridges;
# xr = roads touching any track (for untagged crossings); over = roads that may pass over a
# layer<0 road; n1/n2 = named roads for naming. "out geom" includes node ids, which tell a
# junction (shared node) from a crossing at different levels.

# ---------------------------------------------------------------- projection
LAT0, LON0 = (BBOX[0] + BBOX[2]) / 2, (BBOX[1] + BBOX[3]) / 2
KX, KY = 111_320 * math.cos(math.radians(LAT0)), 110_574


def to_xy(lat: float, lon: float) -> tuple[float, float]:
    return (lon - LON0) * KX, (lat - LAT0) * KY


def to_latlon(x: float, y: float) -> tuple[float, float]:
    return round(y / KY + LAT0, 6), round(x / KX + LON0, 6)


def dist_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    (x1, y1), (x2, y2) = to_xy(*a), to_xy(*b)
    return math.hypot(x1 - x2, y1 - y2)


# ---------------------------------------------------------------- fetching
class FetchError(Exception):
    pass


def fetch_overpass(attempts_per_server: int = 2) -> dict:
    errors = []
    with httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=360, follow_redirects=True) as client:
        for url in OVERPASS_SERVERS:
            for attempt in range(1, attempts_per_server + 1):
                host = url.split("/")[2]
                print(f"  Overpass {host} (attempt {attempt}) ...", flush=True)
                try:
                    r = client.post(url, data={"data": QUERY})
                    text = r.text
                    if r.status_code != 200:
                        raise FetchError(f"HTTP {r.status_code}: {_snippet(text)}")
                    try:
                        data = r.json()
                    except ValueError:
                        raise FetchError(f"not JSON: {_snippet(text)}")
                    if "error" in data:
                        raise FetchError(f"server error: {_snippet(data['error'])}")
                    remark = data.get("remark", "")
                    if "error" in remark.lower():          # timeouts / out of memory return partial data
                        raise FetchError(f"incomplete result: {_snippet(remark)}")
                    if not data.get("elements"):
                        raise FetchError("empty result")
                    print(f"    ok: {len(data['elements'])} ways, "
                          f"data as of {data.get('osm3s', {}).get('timestamp_osm_base', '?')}")
                    data["_fetched_from"] = url
                    return data
                except (httpx.HTTPError, FetchError) as e:
                    msg = f"{host}: {type(e).__name__}: {e}"
                    print(f"    failed: {msg}")
                    errors.append(msg)
                    # a ban or a broken server database ("open64 ... No such file") won't heal in seconds
                    hopeless = re.search(r"banned|no such file|open64", str(e), re.I)
                    if hopeless or attempt == attempts_per_server:
                        break
                    time.sleep(15 * attempt)
    raise FetchError("all Overpass servers failed:\n    " + "\n    ".join(errors))


def _snippet(s: str, n: int = 160) -> str:
    s = re.sub(r"<[^>]+>", " ", str(s))
    return re.sub(r"\s+", " ", s).strip()[:n]


def download_pbf(dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    errors = []
    for url in PBF_URLS:
        dest = dest_dir / url.rsplit("/", 1)[1]
        if dest.exists() and time.time() - dest.stat().st_mtime < 7 * 86400:
            print(f"  using cached {dest.name}")
            return dest
        print(f"  downloading {url} ...", flush=True)
        tmp = dest.with_suffix(".part")
        try:
            with httpx.stream("GET", url, headers={"User-Agent": USER_AGENT}, timeout=120,
                              follow_redirects=True) as r:
                r.raise_for_status()
                total = int(r.headers.get("content-length", 0))
                done, last = 0, 0.0
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
                        done += len(chunk)
                        if time.time() - last > 5:
                            print(f"    {done / 1e6:.0f} / {total / 1e6:.0f} MB", flush=True)
                            last = time.time()
            tmp.replace(dest)
            return dest
        except httpx.HTTPError as e:
            errors.append(f"{url}: {e}")
            tmp.unlink(missing_ok=True)
    raise FetchError("PBF download failed:\n    " + "\n    ".join(errors))


def read_pbf(path: Path) -> dict:
    """Read the extract and keep only the ways the Overpass query would return."""
    import osmium

    s, w, n, e = BBOX
    elements = []
    print(f"  reading {path.name} with pyosmium (a few minutes) ...", flush=True)
    fp = (osmium.FileProcessor(str(path)).with_locations()
          .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
          .with_filter(osmium.filter.KeyFilter("highway", "railway")))
    for way in fp:
        tags = dict(way.tags)
        if not (VEHICLE_RE.match(tags.get("highway", "")) or tags.get("railway") == "rail"
                or ("highway" in tags and "name" in tags)):
            continue
        nds = [(nd.ref, nd.lat, nd.lon) for nd in way.nodes if nd.location.valid()]
        if len(nds) < 2 or not any(s <= la <= n and w <= lo <= e for _, la, lo in nds):
            continue
        elements.append({"type": "way", "id": way.id, "tags": tags,
                         "nodes": [r for r, _, _ in nds],
                         "geometry": [{"lat": la, "lon": lo} for _, la, lo in nds]})
    print(f"    {len(elements)} candidate ways in the Bengaluru bbox")
    return {"elements": select_like_overpass(elements),
            "_fetched_from": _rel(str(path)), "osm3s": {"timestamp_osm_base": "pbf extract"}}


def select_like_overpass(elements: list[dict]) -> list[dict]:
    """Cut a full extract down to what QUERY returns, so both sources behave the same."""
    ways = [w for w in (Way(el) for el in elements) if w.line is not None]
    track = [w for w in ways if w.is_rail]
    rails = [w for w in track if w.is_rail_bridge]
    cands = [w for w in ways if w.is_vehicle and (w.tunnel_tagged or w.layer_negative)]
    neg = [w for w in cands if w.layer_negative]
    keep = {w.id for w in track + cands}
    keep |= {w.id for w in ways if w.is_vehicle and w.bridge}
    for anchors, pred, d in ((rails, lambda w: w.is_vehicle, NEAR_RAIL_M),
                             (track, lambda w: w.is_vehicle, 1),
                             (neg, lambda w: w.is_vehicle, 3),
                             (cands + rails, lambda w: "name" in w.tags, NAME_SEARCH_M)):
        pool = [w for w in ways if pred(w)]
        if not pool or not anchors:
            continue
        tree = STRtree([w.line for w in pool])
        for a in anchors:
            for i in tree.query(a.line, predicate="dwithin", distance=d):
                keep.add(pool[i].id)
    return [el for el in elements if el["id"] in keep]


# ---------------------------------------------------------------- OSM ways
def _layer(v: str | None) -> int | None:
    if not v:
        return None
    m = re.match(r"\s*(-?\d+)", v)
    return int(m.group(1)) if m else None


class Way:
    def __init__(self, el: dict):
        self.id = el["id"]
        self.tags = el.get("tags", {})
        self.nodes = set(el.get("nodes") or [])
        pts = [to_xy(p["lat"], p["lon"]) for p in el.get("geometry") or [] if p]
        self.line = LineString(pts) if len(pts) >= 2 else None
        t = self.tags
        self.bridge = t.get("bridge", "no") != "no"
        self.tunnel = t.get("tunnel", "no") != "no"
        self.layer = _layer(t.get("layer"))
        self.is_vehicle = bool(VEHICLE_RE.match(t.get("highway", "")))
        self.is_rail = t.get("railway") == "rail"
        self.is_rail_bridge = self.is_rail and self.bridge
        self.tunnel_tagged = t.get("tunnel", "no") not in SKIP_TUNNEL
        self.layer_negative = self.layer is not None and self.layer < 0 and not self.bridge

    @property
    def level(self) -> int:
        """Vertical order for comparing two ways that cross."""
        if self.layer is not None:
            return self.layer
        return 1 if self.bridge else -1 if self.tunnel else 0

    @property
    def public_road(self) -> bool:
        t = self.tags
        return (self.is_vehicle and t.get("service") not in SKIP_SERVICE
                and t.get("access") not in ("private", "no")
                and t.get("motor_vehicle") not in ("private", "no")
                and t.get("area") != "yes")

    @property
    def label(self) -> str | None:
        return self.tags.get("name") or self.tags.get("ref")


# ---------------------------------------------------------------- candidates
def find_candidates(elements: list[dict]) -> tuple[list[dict], Counter, list[Way], list[dict]]:
    ways = [w for w in (Way(el) for el in elements) if w.line is not None]
    stats = Counter()
    cands, untagged = [], []

    road_bridges = [w.line for w in ways if w.is_vehicle and w.bridge]
    bridge_tree = STRtree(road_bridges) if road_bridges else None
    # things that can pass over a sunken road: ordinary roads and main-line rail.
    # Flyovers and metro viaducts are deliberately not in here.
    overs = [w for w in ways if (w.is_vehicle and not w.bridge) or w.is_rail]
    over_tree = STRtree([w.line for w in overs]) if overs else None

    def passes_under(w: Way) -> list[Way]:
        """Roads / rail lines that cross over w (no shared node, higher level)."""
        if over_tree is None:
            return []
        hits = []
        for i in over_tree.query(w.line, predicate="intersects"):
            o = overs[i]
            if o.id == w.id or (w.nodes & o.nodes) or o.level <= w.level:
                continue
            if _points(w.line.intersection(o.line)):
                hits.append(o)
        return hits

    # 1. road tunnels / sunken roads
    for w in ways:
        if w.is_vehicle and w.tags.get("tunnel") in ("building_passage", "culvert"):
            stats["skipped: building passage / culvert"] += 1
            continue
        if not (w.is_vehicle and (w.tunnel_tagged or w.layer_negative)) or w.bridge:
            continue
        if not w.public_road:
            stats["skipped: private road / parking ramp"] += 1
            continue
        if w.line.length < MIN_TUNNEL_M:
            stats["skipped: tunnel stub < 8 m"] += 1
            continue
        above = passes_under(w)
        if not w.tunnel_tagged:
            # only a negative layer: believe it when a road or railway really crosses over it
            if not above:
                covered = 0.0
                if bridge_tree is not None:
                    near = [road_bridges[i] for i in bridge_tree.query(w.line, predicate="dwithin", distance=15)]
                    if near:
                        covered = w.line.intersection(unary_union(near).buffer(15)).length
                stats["skipped: layer<0 road at grade under a flyover / metro" if covered
                      else "skipped: layer<0 road with nothing crossing over it"] += 1
                continue
        stats["road tunnel / sunken road ways"] += 1
        cands.append({"kind": "tunnel", "geom": w.line, "ways": [w], "rails": [],
                      "under_rail": sorted(o.id for o in above if o.is_rail)})

    # 2. railway underbridges: where a road crosses under a rail bridge
    roads = [w for w in ways if w.is_vehicle and not w.bridge]
    road_tree = STRtree([w.line for w in roads]) if roads else None
    for rb in (w for w in ways if w.is_rail_bridge):
        rail = _extend(rb.line, RAIL_EXTEND_M)
        for i in road_tree.query(rail, predicate="dwithin", distance=NEAR_RAIL_M) if road_tree else []:
            road = roads[i]
            if road.level >= rb.level or (road.nodes & rb.nodes):
                continue
            if not road.public_road:
                stats["skipped: private road under rail bridge"] += 1
                continue
            for p in _points(road.line.intersection(rail)):
                stats["road x rail-bridge crossings"] += 1
                cands.append({"kind": "rub", "geom": p, "ways": [road], "rails": [rb.id]})

    # 3. for review only: road and track cross with no shared node and no bridge/tunnel/layer
    #    tags on either. Could be an untagged underbridge OR overbridge, so not added to the map.
    for rl in (w for w in ways if w.is_rail and not w.bridge and not w.tunnel and w.layer is None):
        for i in road_tree.query(rl.line, predicate="intersects") if road_tree else []:
            road = roads[i]
            if road.tunnel or road.layer is not None or (road.nodes & rl.nodes) or not road.nodes:
                continue
            for p in _points(road.line.intersection(rl.line)):
                lat, lon = to_latlon(p.x, p.y)
                untagged.append({"lat": lat, "lon": lon, "road_way": road.id, "rail_way": rl.id,
                                 "road": road.label or "", "highway": road.tags.get("highway")})
    stats["untagged road x rail crossings (review file only)"] = len(untagged)
    return cands, stats, ways, untagged


def _extend(line: LineString, d: float) -> LineString:
    c = list(line.coords)

    def push(a, b):  # move point a away from b by d metres
        dx, dy = a[0] - b[0], a[1] - b[1]
        n = math.hypot(dx, dy) or 1
        return (a[0] + dx / n * d, a[1] + dy / n * d)

    return LineString([push(c[0], c[1])] + c + [push(c[-1], c[-2])])


def _points(g) -> list[Point]:
    if g.is_empty:
        return []
    if g.geom_type == "Point":
        return [g]
    if hasattr(g, "geoms"):
        return [p for p in g.geoms if p.geom_type == "Point"]
    return []          # a road running along the bridge, not under it


# ---------------------------------------------------------------- clustering
def cluster(cands: list[dict]) -> list[list[dict]]:
    parent = list(range(len(cands)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    tree = STRtree([c["geom"] for c in cands])
    for i, c in enumerate(cands):
        for j in tree.query(c["geom"], predicate="dwithin", distance=DEDUPE_M):
            a, b = find(i), find(int(j))
            if a != b:
                parent[b] = a
    groups: dict[int, list[dict]] = {}
    for i, c in enumerate(cands):
        groups.setdefault(find(i), []).append(c)
    return list(groups.values())


def summarise(group: list[dict], named_tree, named_ways: list[Way]) -> dict:
    rubs = [c for c in group if c["kind"] == "rub"]
    road_ways = {w.id: w for c in group for w in c["ways"]}
    rail_ids = {r for c in group for r in c["rails"] + c.get("under_rail", [])}
    kind = "railway" if rail_ids else "road"
    if rubs:
        x = sum(c["geom"].x for c in rubs) / len(rubs)
        y = sum(c["geom"].y for c in rubs) / len(rubs)
    else:
        merged = unary_union([c["geom"] for c in group])
        if isinstance(merged, MultiLineString):
            merged = linemerge(merged)
        parts = list(merged.geoms) if hasattr(merged, "geoms") else [merged]
        p = max(parts, key=lambda g: g.length).interpolate(0.5, normalized=True)
        x, y = p.x, p.y
    lat, lon = to_latlon(x, y)

    tunnel_name = next((w.tags["tunnel:name"] for w in road_ways.values() if w.tags.get("tunnel:name")), None)
    labels = Counter(w.label for w in road_ways.values() if w.label)
    road, how = (labels.most_common(1)[0][0], "on") if labels else (None, None)
    if road is None and named_tree is not None:
        pt = Point(x, y)
        idx = named_tree.query(pt, predicate="dwithin", distance=NAME_SEARCH_M)
        if len(idx):
            best = min(idx, key=lambda i: named_ways[i].line.distance(pt))
            road, how = named_ways[best].tags["name"], "near"
    what = "Railway underbridge" if kind == "railway" else "Underpass"
    if tunnel_name:
        name = tunnel_name
    elif road and how == "on" and SELF_NAMED.search(road):
        name = road                     # "Millers Road Underpass", "Kasturinagar Road Under Bridge"
    elif road:
        name = f"{what} {how} {road}"
    else:
        name = f"Unnamed {what.lower()}"
    return {"name": name, "lat": lat, "lon": lon, "type": kind, "road": road,
            "osm_ways": sorted(road_ways), "osm_rail_ways": sorted(rail_ids)}


def build(raw: dict) -> tuple[list[dict], Counter]:
    cands, stats, ways, untagged = find_candidates(raw["elements"])
    write_review(untagged)
    named = [w for w in ways if "name" in w.tags and "highway" in w.tags]
    named_tree = STRtree([w.line for w in named]) if named else None
    found = [summarise(g, named_tree, named) for g in cluster(cands)] if cands else []
    found.sort(key=lambda u: (u["osm_ways"][0], u["lat"]))
    seen = Counter()
    for u in found:
        base = f"osm-{u['osm_ways'][0]}"
        seen[base] += 1
        u["id"] = base if seen[base] == 1 else f"{base}-{seen[base]}"
    # number repeated names west -> east so the list stays readable ("... near NICE Road (3)")
    by_name: dict[str, list[dict]] = {}
    for u in found:
        by_name.setdefault(u["name"], []).append(u)
    for same in by_name.values():
        if len(same) > 1:
            for k, u in enumerate(sorted(same, key=lambda u: (u["lon"], u["lat"])), 1):
                u["name"] = f"{u['name']} ({k})"
    stats["underpasses after dedupe"] = len(found)
    return found, stats


def write_review(untagged: list[dict]) -> None:
    """CSV of road x rail crossings OSM doesn't tag as over- or underbridge. Check each one on
    the ground / imagery; if it is an underbridge, tag the rail bridge in OSM and re-run."""
    kept: list[dict] = []
    for u in untagged:
        if all(dist_m((u["lat"], u["lon"]), (k["lat"], k["lon"])) > DEDUPE_M for k in kept):
            kept.append(u)
    with open(REVIEW_CSV, "w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=["lat", "lon", "road", "highway", "road_way", "rail_way", "osm_link"])
        wr.writeheader()
        for u in kept:
            wr.writerow({**u, "osm_link": f"https://www.openstreetmap.org/#map=19/{u['lat']}/{u['lon']}"})


# ---------------------------------------------------------------- merge with curated list
def load_curated() -> list[dict]:
    if not CURATED.exists():
        # first run: the current underpasses.json is the hand-made list
        src = json.loads(OUT.read_text(encoding="utf-8"))
        cur = [u for u in src["underpasses"] if u.get("source") in (None, "curated")]
        CURATED.write_text(json.dumps({
            "_note": "Hand-curated underpasses with flood history. Coordinates here are the "
                     "original APPROXIMATE ones; scripts/fetch_underpasses.py replaces them with "
                     "OSM coordinates in underpasses.json. Edit this file, not underpasses.json.",
            "underpasses": cur}, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"  saved the {len(cur)} hand-curated entries to {CURATED.relative_to(ROOT)}")
    return json.loads(CURATED.read_text(encoding="utf-8"))["underpasses"]


GENERIC = {"underpass", "underbridge", "under", "bridge", "railway", "road", "main", "cross",
           "circle", "junction", "near", "theatre", "temple", "layout", "nagar", "metro", "unnamed"}
ABBREV = {r"\bORR\b": "Outer Ring Road", r"\bRUB\b": "railway underbridge"}


def name_words(*names: str | None) -> set[str]:
    words = set()
    for n in names:
        n = n or ""
        for pat, full in ABBREV.items():
            n = re.sub(pat, full, n)
        words |= {w for w in re.findall(r"[a-z]{4,}", n.lower()) if w not in GENERIC}
    return words


def merge(osm: list[dict], curated: list[dict]) -> tuple[list[dict], list[str]]:
    """One-to-one, nearest first. A different type, or a distance past CURATED_MATCH_M, is only
    accepted when the names share a distinctive word: moving a flood history onto the wrong
    structure is worse than leaving it at its approximate spot."""
    pairs = []
    for ci, c in enumerate(curated):
        cw = name_words(c["name"])
        for oi, o in enumerate(osm):
            d = dist_m((c["lat"], c["lon"]), (o["lat"], o["lon"]))
            shared = bool(cw & name_words(o["name"], o["road"]))
            same = c.get("type") == o["type"]
            if d <= 150 or (d <= CURATED_MATCH_M and (same or shared)) or (d <= 1.5 * CURATED_MATCH_M and shared):
                cost = d * (0.5 if shared else 1.0) * (1.0 if same else 1.5)
                pairs.append((cost, d, ci, oi))
    pairs.sort()
    match: dict[int, tuple[int, float]] = {}
    used = set()
    for _, d, ci, oi in pairs:
        if ci not in match and oi not in used:
            match[ci] = (oi, d)
            used.add(oi)

    notes, out = [], []
    for ci, c in enumerate(curated):
        if ci in match:
            oi, d = match[ci]
            o = osm[oi]
            out.append({"id": c["id"], "name": c["name"], "lat": o["lat"], "lon": o["lon"],
                        "type": o["type"], "sensitivity": c.get("sensitivity", "moderate"),
                        "known_for": c.get("known_for", ""), "source": "curated+osm",
                        "coords": "osm", "osm_name": o["name"], "road": o["road"],
                        "osm_ways": o["osm_ways"], "osm_rail_ways": o["osm_rail_ways"]})
            flag = "" if c.get("type") == o["type"] else f"  (type {c.get('type')} -> {o['type']}, check)"
            notes.append(f"  {c['id']:<20} moved {d:4.0f} m  -> {o['name']}{flag}")
        else:
            out.append({**c, "source": "curated", "coords": "approximate"})
            notes.append(f"  {c['id']:<20} NO OSM MATCH; kept approximate coordinates{_nearest(c, osm)}")
    for oi, o in enumerate(osm):
        if oi not in used:
            out.append({"id": o["id"], "name": o["name"], "lat": o["lat"], "lon": o["lon"],
                        "type": o["type"], "sensitivity": "unknown", "known_for": "",
                        "source": "osm", "coords": "osm", "road": o["road"],
                        "osm_ways": o["osm_ways"], "osm_rail_ways": o["osm_rail_ways"]})
    return out, notes


# ---------------------------------------------------------------- sensitivity from evidence
RANK = {"unknown": 0, "moderate": 1, "severe": 2}


def apply_evidence(items: list[dict]) -> Counter:
    """Raise (never lower) sensitivity from BBMP's 2020 vulnerable points and dated floods.

    severe   : within the buffer radius of a BBMP 'severely vulnerable' point AND within
               BBMP_SEVERE_MAX_M of it (farther inside the buffer -> moderate), or
               SEVERE_EVENTS+ events in flood_events.csv
    moderate : within the buffer radius of a 'moderately vulnerable' point, or 1+ dated event
    The hand-curated level is a floor. Each item gets `sensitivity_reasons`."""
    changes = Counter()
    points = []
    if BBMP_CSV.exists():
        with BBMP_CSV.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if not r["problem"] and r["category"] in RANK:
                    points.append(r)
    counts = Counter()
    if EVENTS_CSV.exists():
        with EVENTS_CSV.open(encoding="utf-8") as f:
            counts = Counter(r["underpass_id"].strip() for r in csv.DictReader(f) if r["underpass_id"].strip())
    for u in items:
        level = u.get("sensitivity", "unknown")
        reasons = [f"hand-curated: {level}"] if u.get("source", "").startswith("curated") else []
        for pnt in points:
            d = dist_m((u["lat"], u["lon"]), (float(pnt["lat"]), float(pnt["lon"])))
            if d <= float(pnt["buffer_m"]):
                reasons.append(f"BBMP 2020 {pnt['category']}ly vulnerable point '{pnt['location']}' "
                               f"({d:.0f} m, buffer {pnt['buffer_m']} m)")
                cat = pnt["category"]
                if cat == "severe" and d > BBMP_SEVERE_MAX_M:
                    cat = "moderate"                      # big buffers (up to 850 m) over-flag far spots
                if RANK[cat] > RANK[level]:
                    level = cat
        n = counts.get(u["id"], 0)
        if n:
            reasons.append(f"{n} dated flood report(s)")
        if n >= SEVERE_EVENTS:
            level = "severe"
        elif n and RANK["moderate"] > RANK[level]:
            level = "moderate"                            # a dated flood means "has flooded before"
        if level != u.get("sensitivity"):
            changes[f"{u.get('sensitivity')} -> {level}"] += 1
        u["sensitivity"] = level
        u["sensitivity_reasons"] = reasons
    return changes


def _nearest(c: dict, osm: list[dict]) -> str:
    if not osm:
        return ""
    d, i = min((dist_m((c["lat"], c["lon"]), (o["lat"], o["lon"])), i) for i, o in enumerate(osm))
    return f" (nearest OSM underpass: {osm[i]['name']}, {d:.0f} m)"


def _rel(src: str | None) -> str | None:
    """URLs as they are; local files relative to the project (no user paths in the data)."""
    if not src or "://" in src:
        return src
    try:
        return Path(src).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return Path(src).name


def write_out(items: list[dict], raw: dict) -> None:
    head = {
        "_note": "Generated by scripts/fetch_underpasses.py from OpenStreetMap - do not edit by hand; "
                 "edit underpasses_curated.json and re-run. sensitivity: severe = repeatedly flooded "
                 "in news reports, moderate = flooded at least once, unknown = no flood history yet "
                 "(moderate thresholds). coords: osm = taken from OSM geometry, approximate = hand-placed.",
        "_source": {"from": _rel(raw.get("_fetched_from")),
                    "osm_timestamp": raw.get("osm3s", {}).get("timestamp_osm_base"),
                    "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "bbox": list(BBOX)},
    }
    lines = ["{"] + [f"  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False)}," for k, v in head.items()]
    lines.append('  "underpasses": [')
    lines.append(",\n".join("    " + json.dumps(u, ensure_ascii=False) for u in items))
    lines += ["  ]", "}", ""]
    OUT.write_text("\n".join(lines), encoding="utf-8")


# ---------------------------------------------------------------- main
def main(argv=None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--source", choices=["auto", "overpass", "pbf"], default="auto")
    ap.add_argument("--raw", type=Path, help="re-use a saved Overpass JSON instead of downloading")
    ap.add_argument("--pbf", type=Path, help="use this .osm.pbf instead of downloading one")
    ap.add_argument("--dry-run", action="store_true", help="don't write underpasses.json")
    args = ap.parse_args(argv)
    RAW_DIR.mkdir(parents=True, exist_ok=True)

    if args.raw:
        raw = json.loads(args.raw.read_text(encoding="utf-8"))
        if "error" in raw or not raw.get("elements"):
            print(f"{args.raw} holds no data: {_snippet(raw.get('error', 'empty'))}")
            return 1
        raw.setdefault("_fetched_from", _rel(str(args.raw)))
    else:
        raw = None
        if args.source in ("auto", "overpass") and not args.pbf:
            print("Fetching from Overpass")
            try:
                raw = fetch_overpass()
                RAW_OVERPASS.write_text(json.dumps(raw), encoding="utf-8")
                print(f"  raw response saved to {RAW_OVERPASS.relative_to(ROOT)}")
            except FetchError as e:
                print(f"  {e}")
                if args.source == "overpass":
                    return 1
        if raw is None:
            print("Falling back to the OSM extract (PBF)")
            try:
                raw = read_pbf(args.pbf or download_pbf(RAW_DIR / "pbf"))
            except (FetchError, OSError, RuntimeError) as e:
                print(f"  {e}\nNo OSM data; underpasses.json left unchanged.")
                return 1
            RAW_PBF_SUBSET.write_text(json.dumps(raw), encoding="utf-8")
            print(f"  filtered ways saved to {RAW_PBF_SUBSET.relative_to(ROOT)}")

    print("Finding underpasses")
    osm, stats = build(raw)
    for k, v in stats.items():
        print(f"  {k}: {v}")
    if not osm:
        print("No underpasses found; underpasses.json left unchanged.")
        return 1

    print("Matching the hand-curated list")
    items, notes = merge(osm, load_curated())
    print("\n".join(notes))
    print("Applying BBMP vulnerable points and flood history")
    for k, v in apply_evidence(items).items():
        print(f"  sensitivity {k}: {v}")
    kinds = Counter(u["type"] for u in items)
    sens = Counter(u["sensitivity"] for u in items)
    print(f"Total {len(items)} underpasses: {kinds['road']} road, {kinds['railway']} railway; "
          f"sensitivity {dict(sens)}")
    if args.dry_run:
        print("(dry run: underpasses.json not written)")
    else:
        write_out(items, raw)
        print(f"Wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
