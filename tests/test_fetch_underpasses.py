"""scripts/fetch_underpasses.py on small synthetic OSM data (no network)."""
import itertools

import pytest

pytest.importorskip("shapely")
from scripts import fetch_underpasses as fu  # noqa: E402

LAT, LON = 12.97, 77.59
D = 0.0001          # ~11 m
_ids = itertools.count(1000)


def way(tags, pts, nodes=None):
    """pts are (dy, dx) offsets in units of D from (LAT, LON)."""
    nodes = nodes or [next(_ids) for _ in pts]
    return {"type": "way", "id": next(_ids), "tags": tags, "nodes": nodes,
            "geometry": [{"lat": LAT + dy * D, "lon": LON + dx * D} for dy, dx in pts]}


def ns_road(x, tags, y0=-5, y1=5):
    return way(tags, [(y0, x), (0, x), (y1, x)])


def ew_rail(y, tags, x0=-10, x1=10):
    return way(tags, [(y, x0), (y, x1)])


def test_dual_carriageway_under_rail_bridge_is_one_rub():
    els = [ew_rail(0, {"railway": "rail", "bridge": "yes", "layer": "1"}),
           ns_road(0, {"highway": "primary", "name": "Old Madras Road"}),
           ns_road(2, {"highway": "primary", "name": "Old Madras Road"})]   # other carriageway, 22 m away
    found, _ = fu.build({"elements": els})
    assert len(found) == 1
    u = found[0]
    assert u["type"] == "railway" and u["name"] == "Railway underbridge on Old Madras Road"
    assert abs(u["lat"] - LAT) < D


def test_metro_viaduct_footway_and_private_road_are_ignored():
    els = [ew_rail(0, {"railway": "subway", "bridge": "viaduct", "layer": "2"}),
           ns_road(0, {"highway": "primary", "name": "Below the metro"}),
           ew_rail(30, {"railway": "rail", "bridge": "yes"}),
           way({"highway": "footway"}, [(25, 0), (35, 0)]),
           way({"highway": "service", "access": "private"}, [(25, 3), (35, 3)])]
    found, _ = fu.build({"elements": els})
    assert found == []


def test_tunnel_under_rail_line_is_railway_and_keeps_its_own_name():
    els = [ew_rail(0, {"railway": "rail"}),
           ns_road(0, {"highway": "tertiary", "name": "Millers Road Underpass", "tunnel": "yes", "layer": "-1"})]
    found, _ = fu.build({"elements": els})
    assert [(u["type"], u["name"]) for u in found] == [("railway", "Millers Road Underpass")]


def test_layer_only_road_needs_something_crossing_over_it():
    under_flyover = [ew_rail(0, {"highway": "primary", "bridge": "yes", "layer": "1", "name": "Flyover"}),
                     ns_road(0, {"highway": "residential", "layer": "-1"})]
    alone = [ns_road(100, {"highway": "residential", "layer": "-1"})]
    real = [ew_rail(200, {"highway": "secondary", "name": "Cross Street"}, 190, 210),
            ns_road(200, {"highway": "secondary", "layer": "-1", "name": "Sunken Road"}, 195, 205)]
    found, stats = fu.build({"elements": under_flyover + alone + real})
    assert [u["name"] for u in found] == ["Underpass on Sunken Road"]
    assert stats["skipped: layer<0 road at grade under a flyover / metro"] == 1
    assert stats["skipped: layer<0 road with nothing crossing over it"] == 1


def test_junction_is_not_a_crossing():
    shared = next(_ids)
    road = way({"highway": "residential", "layer": "-1"}, [(-5, 0), (0, 0), (5, 0)], [next(_ids), shared, next(_ids)])
    side = way({"highway": "residential"}, [(0, -5), (0, 0), (0, 5)], [next(_ids), shared, next(_ids)])
    assert fu.build({"elements": [road, side]})[0] == []


def test_unnamed_road_borrows_nearest_named_road():
    els = [ew_rail(0, {"railway": "rail", "bridge": "yes"}),
           ns_road(0, {"highway": "residential"}),
           way({"highway": "residential", "name": "5th Cross Road"}, [(8, -5), (8, 5)])]
    found, _ = fu.build({"elements": els})
    assert found[0]["name"] == "Railway underbridge near 5th Cross Road"


def test_merge_keeps_curated_fields_and_takes_osm_coordinates():
    osm = [{"id": "osm-1", "name": "Underpass on X", "lat": LAT, "lon": LON, "type": "road",
            "road": "X", "osm_ways": [1], "osm_rail_ways": []},
           {"id": "osm-2", "name": "Railway underbridge on Y", "lat": LAT + 0.05, "lon": LON,
            "type": "railway", "road": "Y", "osm_ways": [2], "osm_rail_ways": [9]}]
    curated = [{"id": "kr-circle", "name": "KR Circle underpass", "lat": LAT + 0.001, "lon": LON,
                "type": "road", "sensitivity": "severe", "known_for": "May 2023 drowning"},
               {"id": "far-away", "name": "Lost", "lat": 13.2, "lon": 77.8, "type": "road",
                "sensitivity": "moderate", "known_for": ""}]
    items, _ = fu.merge(osm, curated)
    by = {u["id"]: u for u in items}
    assert by["kr-circle"]["lat"] == LAT and by["kr-circle"]["sensitivity"] == "severe"
    assert by["kr-circle"]["known_for"] == "May 2023 drowning"
    assert by["far-away"]["coords"] == "approximate"
    assert by["osm-2"]["sensitivity"] == "unknown"
    assert len(items) == 3


def test_evidence_raises_never_lowers_and_caps_bbmp(tmp_path, monkeypatch):
    bbmp = tmp_path / "bbmp.csv"
    bbmp.write_text(
        "zone,category,sl_no,location,lat,lon,buffer_m,remarks,problem\n"
        f"E,severe,1,Big drain,{LAT},{LON},850,,\n"
        f"E,severe,2,Bad point,{LAT},{LON},850,,missing coordinates\n", encoding="utf-8")
    ev = tmp_path / "events.csv"
    ev.write_text("underpass_id,date,time_observed_ist,source_url,notes,cause\n"
                  + "".join(f"many,2024-0{i}-01,,https://x,,rain\n" for i in (1, 2, 3))
                  + "once,2024-01-01,,https://x,,rain\n", encoding="utf-8")
    monkeypatch.setattr(fu, "BBMP_CSV", bbmp)
    monkeypatch.setattr(fu, "EVENTS_CSV", ev)
    m = 1 / 111_320                                       # degrees per metre (latitude)
    items = [
        {"id": "near", "lat": LAT + 200 * m, "lon": LON, "sensitivity": "unknown"},     # 200 m -> severe
        {"id": "far", "lat": LAT + 500 * m, "lon": LON, "sensitivity": "unknown"},      # 500 m, in buffer -> moderate only
        {"id": "out", "lat": LAT + 2000 * m, "lon": LON, "sensitivity": "unknown"},     # outside buffer
        {"id": "many", "lat": LAT + 3000 * m, "lon": LON, "sensitivity": "moderate"},   # 3 events -> severe
        {"id": "once", "lat": LAT + 3000 * m, "lon": LON, "sensitivity": "unknown"},    # 1 event -> moderate
        {"id": "kept", "lat": LAT + 3000 * m, "lon": LON, "sensitivity": "severe",
         "source": "curated"},                                                          # never lowered
    ]
    fu.apply_evidence(items)
    got = {u["id"]: u["sensitivity"] for u in items}
    assert got == {"near": "severe", "far": "moderate", "out": "unknown",
                   "many": "severe", "once": "moderate", "kept": "severe"}
    assert all("Bad point" not in r for u in items for r in u["sensitivity_reasons"])
