"""OpenMeteoSource batching, with a mocked HTTP client (no network)."""
import asyncio

import httpx
import pytest

from app.rain import OpenMeteoSource


def mock_source(handler, calls):
    def wrapped(request):
        calls.append(request)
        return handler(request)
    return OpenMeteoSource(600, client_factory=lambda: httpx.AsyncClient(transport=httpx.MockTransport(wrapped)))


def per_location(request):
    """Rain per 15 min = latitude's last two digits / 10 (12.87 -> 8.7), so each cell is distinguishable."""
    lats = request.url.params["latitude"].split(",")
    rows = [{"minutely_15": {"precipitation": [int(la[-2:]) / 10] * 16}} for la in lats]
    return httpx.Response(200, json=rows if len(rows) > 1 else rows[0])


def ups(n):
    return [{"id": f"u{i}", "lat": 12.80 + i * 0.01, "lon": 77.50} for i in range(n)]


def test_batches_fifty_cells_per_request_and_maps_each_cell():
    calls = []
    src = mock_source(per_location, calls)
    out = asyncio.run(src.readings(ups(120)))
    assert len(calls) == 3                                   # 50 + 50 + 20
    assert [len(c.url.params["latitude"].split(",")) for c in calls] == [50, 50, 20]
    assert len(out) == 120
    assert out["u7"].last_1h == 34.8 and out["u8"].last_1h == 35.2   # lat 12.87 -> 8.7 mm / 15 min


def test_same_cell_shares_one_reading_and_cache_avoids_refetch():
    calls = []
    src = mock_source(per_location, calls)
    two = [{"id": "a", "lat": 12.971, "lon": 77.591}, {"id": "b", "lat": 12.968, "lon": 77.594}]
    out = asyncio.run(src.readings(two))
    assert len(calls) == 1 and out["a"] is out["b"]          # single location -> plain object handled
    asyncio.run(src.readings(two))
    assert len(calls) == 1                                    # served from the 10-minute cache


def test_total_failure_raises_so_app_falls_back_to_reports():
    calls = []
    src = mock_source(lambda r: httpx.Response(503, text="down"), calls)
    with pytest.raises(RuntimeError):
        asyncio.run(src.readings(ups(3)))


def test_one_failed_batch_keeps_the_others():
    calls = []

    def flaky(request):
        return httpx.Response(500) if len(calls) == 2 else per_location(request)
    out = asyncio.run(mock_source(flaky, calls).readings(ups(60)))
    assert len(calls) == 2 and len(out) == 50                # second batch (10 cells) missing, no crash
