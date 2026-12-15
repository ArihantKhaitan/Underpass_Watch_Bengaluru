"""Citizen reports stored in SQLite."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .risk import Report

SCHEMA = """
CREATE TABLE IF NOT EXISTS reports (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  underpass_id TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('flooded','clear')),
  client TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reports_up_time ON reports(underpass_id, created_at);
"""


class ReportStore:
    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.executescript(SCHEMA)

    def add(self, underpass_id: str, status: str, client: str, cooldown_min: int,
            now: datetime | None = None) -> bool:
        """Returns False if this client reported this underpass too recently."""
        now = now or datetime.now(timezone.utc)
        since = (now - timedelta(minutes=cooldown_min)).isoformat()
        dup = self.conn.execute(
            "SELECT 1 FROM reports WHERE underpass_id=? AND client=? AND created_at>=?",
            (underpass_id, client, since)).fetchone()
        if dup:
            return False
        self.conn.execute(
            "INSERT INTO reports (underpass_id, status, client, created_at) VALUES (?,?,?,?)",
            (underpass_id, status, client, now.isoformat()))
        self.conn.commit()
        return True

    def recent(self, window_min: int, now: datetime | None = None) -> dict[str, list[Report]]:
        now = now or datetime.now(timezone.utc)
        since = (now - timedelta(minutes=window_min)).isoformat()
        out: dict[str, list[Report]] = {}
        for uid, status, ts in self.conn.execute(
                "SELECT underpass_id, status, created_at FROM reports WHERE created_at>=?", (since,)):
            out.setdefault(uid, []).append(Report(status, datetime.fromisoformat(ts)))
        return out

    def counts(self, underpass_id: str, window_min: int, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        since = (now - timedelta(minutes=window_min)).isoformat()
        out = {"flooded": 0, "clear": 0}
        for status, n in self.conn.execute(
                "SELECT status, COUNT(*) FROM reports WHERE underpass_id=? AND created_at>=? GROUP BY status",
                (underpass_id, since)):
            out[status] = n
        return out

    def export_rows(self, with_client: bool = False, token: str = ""):
        """All reports, for building the flood-history dataset."""
        cols = "underpass_id, status, client, created_at" if with_client else "underpass_id, status, created_at"
        return self.conn.execute(f"SELECT {cols} FROM reports ORDER BY created_at").fetchall()


class SupabaseReportStore:
    """Same interface as ReportStore, backed by Supabase (see supabase/migrations).

    Uses only the publishable key: the table is closed to the API and every call goes
    through a narrow SECURITY DEFINER function. `client` is expected to be a salted hash
    already; raw addresses are never sent."""

    def __init__(self, url: str, key: str, timeout: float = 8.0):
        import httpx
        self.base = url.rstrip("/") + "/rest/v1/rpc/"
        self.http = httpx.Client(timeout=timeout, headers={
            "apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"})

    def _rpc(self, fn: str, **args):
        r = self.http.post(self.base + fn, json=args)
        if r.status_code in (400, 401, 403) and "forbidden" in r.text:
            raise PermissionError("forbidden")
        r.raise_for_status()
        return r.json()

    def add(self, underpass_id: str, status: str, client: str, cooldown_min: int,
            now: datetime | None = None) -> bool:
        # cooldown is fixed at 10 min inside uw_add_report (matches REPORT_COOLDOWN_MIN)
        return bool(self._rpc("uw_add_report", p_underpass_id=underpass_id,
                              p_status=status, p_client_hash=client))

    def recent(self, window_min: int, now: datetime | None = None) -> dict[str, list[Report]]:
        out: dict[str, list[Report]] = {}
        for row in self._rpc("uw_recent_reports", p_window_min=window_min):
            out.setdefault(row["underpass_id"], []).append(
                Report(row["status"], datetime.fromisoformat(row["created_at"])))
        return out

    def counts(self, underpass_id: str, window_min: int, now: datetime | None = None) -> dict:
        out = {"flooded": 0, "clear": 0}
        for row in self._rpc("uw_report_counts", p_underpass_id=underpass_id, p_window_min=window_min):
            out[row["status"]] = int(row["n"])
        return out

    def export_rows(self, with_client: bool = False, token: str = ""):
        rows = self._rpc("uw_export_reports", p_token=token)
        if with_client:
            return [(r["underpass_id"], r["status"], r["client_hash"], r["created_at"]) for r in rows]
        return [(r["underpass_id"], r["status"], r["created_at"]) for r in rows]
