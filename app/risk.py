"""Turns rainfall + citizen reports into a green / amber / red status.

Safety-first rules:
  * Rain alone can raise the level. "It's clear" reports never lower a red
    caused by rain -- a dry report from 40 minutes ago is not proof.
  * Fresh "flooded" reports can raise the level even when rain looks low
    (blocked drains, upstream rain, broken pumps).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from .rain import RainReading

LEVELS = ["green", "amber", "red"]


@dataclass
class Report:
    status: str            # "flooded" | "clear"
    created_at: datetime


@dataclass
class Assessment:
    level: str
    reasons: list[str] = field(default_factory=list)
    rain_1h: float = 0.0
    rain_3h: float = 0.0
    forecast_1h: float = 0.0
    flooded_reports: int = 0
    clear_reports: int = 0


def _raise(current: str, new: str) -> str:
    return new if LEVELS.index(new) > LEVELS.index(current) else current


def report_score(reports: list[Report], status: str, now: datetime, window_min: int) -> float:
    """Sum of reports weighted by freshness (1.0 = just now, 0 = window end)."""
    score = 0.0
    for r in reports:
        age = (now - r.created_at).total_seconds() / 60
        if r.status == status and 0 <= age < window_min:
            score += 1 - age / window_min
    return score


def assess(rain: RainReading | None, thresholds: dict, reports: list[Report],
           now: datetime | None = None, window_min: int = 90) -> Assessment:
    now = now or datetime.now(timezone.utc)
    a = Assessment(level="green")

    if rain is None:
        a.reasons.append("No rainfall data right now")
    else:
        a.rain_1h, a.rain_3h, a.forecast_1h = rain.last_1h, rain.last_3h, rain.next_1h
        t = thresholds
        if a.rain_1h >= t["red_1h"]:
            a.level = _raise(a.level, "red")
            a.reasons.append(f"{a.rain_1h} mm in the last hour (flood level here ~{t['red_1h']} mm)")
        elif a.rain_3h >= t["red_3h"]:
            a.level = _raise(a.level, "red")
            a.reasons.append(f"{a.rain_3h} mm in the last 3 hours (flood level here ~{t['red_3h']} mm)")
        elif a.rain_1h >= t["amber_1h"]:
            a.level = _raise(a.level, "amber")
            a.reasons.append(f"{a.rain_1h} mm in the last hour")
        if a.level != "red" and a.rain_1h + a.forecast_1h >= t["red_1h"]:
            a.level = _raise(a.level, "amber")
            a.reasons.append(f"{a.forecast_1h} mm more expected in the next hour")

    flooded = report_score(reports, "flooded", now, window_min)
    clear = report_score(reports, "clear", now, window_min)
    a.flooded_reports = sum(1 for r in reports if r.status == "flooded"
                            and (now - r.created_at).total_seconds() < window_min * 60)
    a.clear_reports = sum(1 for r in reports if r.status == "clear"
                          and (now - r.created_at).total_seconds() < window_min * 60)
    if flooded >= 1.5:
        a.level = _raise(a.level, "red")
        a.reasons.append(f"{a.flooded_reports} people reported it flooded recently")
    elif flooded >= 0.6:
        a.level = _raise(a.level, "amber")
        a.reasons.append("Someone reported it flooded recently")

    if a.level == "green" and not a.reasons:
        a.reasons.append("No significant rain nearby")
    if clear >= 1.0 and a.level != "green":
        a.reasons.append(f"{a.clear_reports} recent 'looks clear' report(s), treat with caution")
    return a
