from fastapi.testclient import TestClient

from app.history import load_flood_history
from app.main import UNDERPASSES, create_app
from app.rain import DemoStormSource
from app.reports import ReportStore

CSV = """underpass_id,date,time_observed_ist,source_url,notes
kr-circle,2022-09-05,20:00,https://example.org/a,time approx
kr-circle,2024-05-12,,https://example.org/b,no time in source
,2023-10-10,18:00,https://example.org/c,Unmapped: Somewhere RUB
panathur-rub,2021-10-21,19:30,javascript:alert(1),bad url kept out
x,2020-01-01,10:00,https://example.org/d,EXAMPLE row
"""


def write(tmp_path):
    p = tmp_path / "events.csv"
    p.write_text(CSV, encoding="utf-8")
    return p


def test_loader_groups_sorts_and_skips(tmp_path):
    h = load_flood_history(write(tmp_path))
    assert set(h) == {"kr-circle", "panathur-rub"}          # blank id and EXAMPLE row skipped
    assert [e["date"] for e in h["kr-circle"]] == ["2024-05-12", "2022-09-05"]  # newest first
    assert h["kr-circle"][0]["time"] == ""
    assert h["panathur-rub"][0]["source_url"] == ""          # non-http link dropped


def test_missing_file_is_empty(tmp_path):
    assert load_flood_history(tmp_path / "nope.csv") == {}


def test_api_carries_flood_history(tmp_path):
    c = TestClient(create_app(rain_source=DemoStormSource(),
                              store=ReportStore(str(tmp_path / "r.db")),
                              events_path=write(tmp_path)))
    ups = {u["id"]: u for u in c.get("/api/underpasses").json()}
    assert len(ups) == len(UNDERPASSES)
    assert len(ups["kr-circle"]["flood_history"]) == 2
    st = {u["id"]: u for u in c.get("/api/status").json()["underpasses"]}
    assert st["kr-circle"]["flood_history"][0]["source_url"] == "https://example.org/b"
    assert all(isinstance(u["flood_history"], list) for u in st.values())


def test_real_events_file_ids_exist():
    """Every mapped id in data/flood_events.csv must be a real underpass."""
    from app import config
    h = load_flood_history(config.EVENTS_PATH)
    ids = {u["id"] for u in UNDERPASSES}
    assert h, "no mapped events loaded"
    assert set(h) <= ids, set(h) - ids
