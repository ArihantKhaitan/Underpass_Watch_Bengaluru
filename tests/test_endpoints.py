from fastapi.testclient import TestClient

from app import config
from app.main import UNDERPASSES, create_app
from app.rain import DemoStormSource
from app.reports import ReportStore


def client(tmp_path):
    return TestClient(create_app(rain_source=DemoStormSource(),
                                 store=ReportStore(str(tmp_path / "r.db"))))


def test_history_endpoint(tmp_path):
    c = client(tmp_path)
    c.post("/api/reports", json={"underpass_id": "kr-circle", "status": "flooded"})
    r = c.get("/api/history/kr-circle").json()
    assert r["name"] and r["threshold_source"].startswith(("default", "calibrated"))
    assert r["citizen_reports_30d"] == {"flooded": 1, "clear": 0}
    assert all({"date", "source_url"} <= set(e) for e in r["flood_history"])
    assert c.get("/api/history/nope").status_code == 404


def test_status_has_threshold_source(tmp_path):
    items = client(tmp_path).get("/api/status").json()["underpasses"]
    assert len(items) == len(UNDERPASSES)
    assert all(u["threshold_source"] and u["thresholds"]["red_1h"] > 0 for u in items)


def test_reports_csv_needs_token_and_hides_ip(tmp_path, monkeypatch):
    c = client(tmp_path)
    monkeypatch.setattr(config, "ADMIN_TOKEN", "")
    assert c.get("/api/reports.csv").status_code == 403          # disabled when unset
    monkeypatch.setattr(config, "ADMIN_TOKEN", "s3cret")
    c.post("/api/reports", json={"underpass_id": "kr-circle", "status": "clear"})
    assert c.get("/api/reports.csv?token=wrong").status_code == 403
    r = c.get("/api/reports.csv", headers={"X-Admin-Token": "s3cret"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    lines = r.text.strip().splitlines()
    assert lines[0].startswith("underpass_id,underpass_name,status")
    assert "kr-circle" in lines[1] and "testclient" not in r.text


def test_reports_db_outage_keeps_map_working(tmp_path):
    class DownStore(ReportStore):
        def recent(self, *a, **k):
            raise ConnectionError("db down")
    c = TestClient(create_app(rain_source=DemoStormSource(), store=DownStore(str(tmp_path / "r.db"))))
    r = c.get("/api/status")
    assert r.status_code == 200 and "db down" in r.json()["reports_error"]
    assert len(r.json()["underpasses"]) == len(UNDERPASSES)


def test_supabase_store_calls_rpcs(monkeypatch):
    import httpx
    from app.reports import SupabaseReportStore
    calls = []

    def handler(req):
        fn = req.url.path.rsplit("/", 1)[-1]
        calls.append((fn, req.headers.get("apikey")))
        if fn == "uw_add_report":
            return httpx.Response(200, json=True)
        if fn == "uw_recent_reports":
            return httpx.Response(200, json=[{"underpass_id": "kr-circle", "status": "flooded",
                                              "created_at": "2026-12-15T10:00:00+00:00"}])
        return httpx.Response(401, json={"message": "forbidden"})
    s = SupabaseReportStore("https://x.supabase.co", "pk")
    s.http = httpx.Client(transport=httpx.MockTransport(handler), headers=s.http.headers)
    assert s.add("kr-circle", "flooded", "abcdef0123456789", 10) is True
    assert len(s.recent(90)["kr-circle"]) == 1
    import pytest
    with pytest.raises(PermissionError):
        s.export_rows(token="nope")
    assert all(k == "pk" for _, k in calls)
