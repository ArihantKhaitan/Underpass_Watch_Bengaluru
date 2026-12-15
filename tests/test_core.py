import asyncio
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import create_app
from app.rain import DemoStormSource, RainReading
from app.reports import ReportStore
from app.risk import Report, assess
from scripts.calibrate import rain_before, suggest

T = {"amber_1h": 15.0, "red_1h": 30.0, "red_3h": 50.0}
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)


def rain(per15, forecast=0.0):
    return RainReading([per15] * 12, [forecast] * 4)


def test_dry_is_green():
    assert assess(rain(0), T, [], NOW).level == "green"


def test_heavy_hour_is_red():
    a = assess(rain(8), T, [], NOW)          # 32 mm / h
    assert a.level == "red" and a.rain_1h == 32


def test_long_steady_rain_is_red_via_3h():
    a = assess(rain(4.5), T, [], NOW)        # 18 mm/h, 54 mm/3h
    assert a.level == "red"


def test_moderate_is_amber():
    assert assess(rain(4), T, [], NOW).level == "amber"   # 16 mm/h, 48 mm/3h


def test_forecast_raises_to_amber():
    a = assess(rain(1, forecast=7), T, [], NOW)           # 4 now + 28 coming
    assert a.level == "amber"


def test_two_fresh_flood_reports_make_red_without_rain():
    reps = [Report("flooded", NOW - timedelta(minutes=5)), Report("flooded", NOW - timedelta(minutes=10))]
    assert assess(rain(0), T, reps, NOW).level == "red"


def test_old_reports_ignored():
    reps = [Report("flooded", NOW - timedelta(minutes=120))] * 3
    assert assess(rain(0), T, reps, NOW).level == "green"


def test_clear_reports_never_lower_rain_red():
    reps = [Report("clear", NOW - timedelta(minutes=1))] * 5
    assert assess(rain(8), T, reps, NOW).level == "red"


def test_missing_rain_still_uses_reports():
    reps = [Report("flooded", NOW)]
    assert assess(None, T, reps, NOW).level == "amber"


def test_demo_storm_produces_variation():
    ups = [{"id": "a", "lat": 12.97, "lon": 77.50}, {"id": "b", "lat": 13.10, "lon": 77.75}]
    r = asyncio.run(DemoStormSource(clock=lambda: 0).readings(ups))
    assert r["a"].last_1h > r["b"].last_1h


def test_report_cooldown(tmp_path):
    s = ReportStore(str(tmp_path / "r.db"))
    assert s.add("kr-circle", "flooded", "1.2.3.4", 10, NOW)
    assert not s.add("kr-circle", "flooded", "1.2.3.4", 10, NOW + timedelta(minutes=5))
    assert s.add("kr-circle", "flooded", "1.2.3.4", 10, NOW + timedelta(minutes=11))


def test_api_end_to_end(tmp_path):
    app = create_app(rain_source=DemoStormSource(), store=ReportStore(str(tmp_path / "r.db")))
    c = TestClient(app)
    assert len(c.get("/api/underpasses").json()) >= 20
    st = c.get("/api/status").json()
    assert st["rain_error"] is None and all(u["level"] in ("green", "amber", "red") for u in st["underpasses"])
    assert c.post("/api/reports", json={"underpass_id": "kr-circle", "status": "flooded"}).status_code == 201
    assert c.post("/api/reports", json={"underpass_id": "kr-circle", "status": "flooded"}).status_code == 429
    assert c.post("/api/reports", json={"underpass_id": "nope", "status": "flooded"}).status_code == 404
    assert c.get("/").status_code == 200


def test_rain_outage_does_not_crash(tmp_path):
    class Broken:
        name = "broken"
        async def readings(self, u): raise RuntimeError("down")
    c = TestClient(create_app(rain_source=Broken(), store=ReportStore(str(tmp_path / "r.db"))))
    st = c.get("/api/status").json()
    assert st["rain_error"] and all(u["level"] == "green" for u in st["underpasses"])


def test_calibration_helpers():
    hourly = {datetime(2023, 5, 21, h): v for h, v in [(13, 5.0), (14, 20.0), (15, 30.0)]}
    obs = datetime(2023, 5, 21, 15, 40)
    assert rain_before(hourly, obs, 1) == 30.0 and rain_before(hourly, obs, 3) == 55.0
    assert suggest([20, 25, 30, 40, 60]) <= 25
