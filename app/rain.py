"""Rainfall sources. Each returns, per underpass id, a RainReading."""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field

import httpx


@dataclass
class RainReading:
    past_15min: list[float]          # oldest -> newest, last 3 h (12 values), mm
    forecast_15min: list[float] = field(default_factory=list)  # next 1 h, mm
    source: str = ""

    @property
    def last_1h(self) -> float:
        return round(sum(self.past_15min[-4:]), 1)

    @property
    def last_3h(self) -> float:
        return round(sum(self.past_15min[-12:]), 1)

    @property
    def next_1h(self) -> float:
        return round(sum(self.forecast_15min[:4]), 1)


class OpenMeteoSource:
    """Live 15-minute rainfall from Open-Meteo (free, no key). Model-based, so it
    smooths very local cloudbursts; swap in KSNDMC gauges when you get access.

    Underpasses are grouped into ~1 km cells; up to BATCH cells go in one request
    (comma-separated latitude/longitude lists), so ~150 cells cost 3 calls."""

    URL = "https://api.open-meteo.com/v1/forecast"
    name = "Open-Meteo 15-min model"
    BATCH = 50

    def __init__(self, cache_seconds: int = 600, client_factory=None):
        self.cache_seconds = cache_seconds
        self._cache: dict[tuple, tuple[float, RainReading]] = {}
        self._client_factory = client_factory or (lambda: httpx.AsyncClient(timeout=20))

    @staticmethod
    def cell(lat: float, lon: float) -> tuple[float, float]:
        return (round(lat, 2), round(lon, 2))   # ~1 km cells share one reading

    async def _fetch_batch(self, client, cells: list[tuple[float, float]]) -> dict:
        r = await client.get(self.URL, params={
            "latitude": ",".join(f"{c[0]:.2f}" for c in cells),
            "longitude": ",".join(f"{c[1]:.2f}" for c in cells),
            "minutely_15": "precipitation",
            "past_minutely_15": 12, "forecast_minutely_15": 4,
            "timezone": "Asia/Kolkata",
        })
        r.raise_for_status()
        data = r.json()
        rows = data if isinstance(data, list) else [data]   # one location -> plain object
        if len(rows) != len(cells):
            raise ValueError(f"Open-Meteo returned {len(rows)} locations for {len(cells)} requested")
        out = {}
        for c, row in zip(cells, rows):
            vals = [v or 0.0 for v in row["minutely_15"]["precipitation"]]
            out[c] = RainReading(past_15min=vals[:12], forecast_15min=vals[12:16], source=self.name)
        return out

    async def readings(self, underpasses: list[dict]) -> dict[str, RainReading]:
        now = time.time()
        cells = {self.cell(u["lat"], u["lon"]) for u in underpasses}
        stale = sorted(c for c in cells
                       if not (c in self._cache and now - self._cache[c][0] < self.cache_seconds))
        errors = []
        if stale:
            async with self._client_factory() as client:
                for i in range(0, len(stale), self.BATCH):
                    batch = stale[i:i + self.BATCH]
                    try:
                        for c, reading in (await self._fetch_batch(client, batch)).items():
                            self._cache[c] = (now, reading)
                    except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
                        errors.append(e)          # keep going; other batches may work
        out = {}
        for u in underpasses:
            hit = self._cache.get(self.cell(u["lat"], u["lon"]))
            # an older cached reading (< 1 h) beats nothing if this refresh failed
            if hit and now - hit[0] < max(self.cache_seconds, 3600):
                out[u["id"]] = hit[1]
        if not out and errors:
            raise RuntimeError(f"Open-Meteo failed: {errors[0]}")   # -> reports-only mode
        return out


class DemoStormSource:
    """A fake storm cell that sweeps across the city every 30 minutes, so the
    map changes colour while you develop without internet or rain."""

    name = "DEMO storm (simulated, not real rain)"

    def __init__(self, clock=time.time):
        self.clock = clock

    def _intensity(self, lat: float, lon: float, t: float) -> float:
        phase = (t % 1800) / 1800                       # 0..1 over 30 min
        cx = 77.50 + 0.25 * phase                       # moves west -> east
        cy = 12.97 + 0.04 * math.sin(phase * math.pi)
        d = math.hypot(lon - cx, lat - cy)
        return round(max(0.0, 14.0 * math.exp(-(d / 0.035) ** 2)), 2)  # mm per 15 min

    async def readings(self, underpasses: list[dict]) -> dict[str, RainReading]:
        now = self.clock()
        out = {}
        for u in underpasses:
            past = [self._intensity(u["lat"], u["lon"], now - 900 * (11 - i)) for i in range(12)]
            fut = [self._intensity(u["lat"], u["lon"], now + 900 * (i + 1)) for i in range(4)]
            out[u["id"]] = RainReading(past, fut, self.name)
        return out


class VarunaMitraSource:
    """KSNDMC's 100 ward rain gauges (15-min telemetry) -- the best data source.

    Not built yet: there is no public API. Two routes:
      1. Ask KSNDMC (Hydrology wing) for a data-sharing arrangement or feed.
      2. Look at what the Varuna Mitra website loads in your browser's Network
         tab; if it calls a JSON endpoint, wrap it here (be polite: cache, and
         don't poll more than every 15 minutes).
    Map each underpass to its nearest gauge using the KML of gauge locations
    on data.opencity.in.
    """

    name = "KSNDMC Varuna Mitra"

    async def readings(self, underpasses):
        raise NotImplementedError(self.__doc__)


def make_source(kind: str, cache_seconds: int = 600):
    if kind == "demo":
        return DemoStormSource()
    if kind == "varunamitra":
        return VarunaMitraSource()
    return OpenMeteoSource(cache_seconds)
