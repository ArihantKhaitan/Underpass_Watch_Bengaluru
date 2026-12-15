"""Dated flood history per underpass, from data/flood_events.csv."""
from __future__ import annotations

import csv
from collections import defaultdict
from pathlib import Path


def load_flood_history(path: Path | str) -> dict[str, list[dict]]:
    """{underpass_id: [ {date, time, source_url, notes}, ... newest first ]}.

    Rows with a blank underpass_id (place not matched yet) and template EXAMPLE rows
    are skipped. A missing file means no history, not an error."""
    path = Path(path)
    out: dict[str, list[dict]] = defaultdict(list)
    if not path.exists():
        return {}
    with path.open(newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            uid = (row.get("underpass_id") or "").strip()
            notes = (row.get("notes") or "").strip()
            if not uid or "EXAMPLE" in notes.upper():
                continue
            url = (row.get("source_url") or "").strip()
            out[uid].append({
                "date": (row.get("date") or "").strip(),
                "time": (row.get("time_observed_ist") or "").strip(),
                "source_url": url if url.startswith(("http://", "https://")) else "",
                "notes": notes,
                "cause": (row.get("cause") or "").strip(),
            })
    for events in out.values():
        events.sort(key=lambda e: (e["date"], e["time"]), reverse=True)
    return dict(out)
