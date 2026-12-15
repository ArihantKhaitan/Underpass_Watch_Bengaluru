"""Settings, read from environment variables."""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

# "openmeteo" (live, needs internet), "demo" (simulated storm), "varunamitra" (not built yet)
RAIN_SOURCE = os.getenv("RAIN_SOURCE", "openmeteo")
DB_PATH = os.getenv("DB_PATH", str(BASE_DIR.parent / "data" / "reports.sqlite3"))
RAIN_CACHE_SECONDS = int(os.getenv("RAIN_CACHE_SECONDS", "600"))

# Starting thresholds in mm. These are PLACEHOLDERS until scripts/calibrate.py
# has real flood events to learn from. Severe spots use lower thresholds.
THRESHOLDS = {
    "moderate": {"amber_1h": 15.0, "red_1h": 30.0, "red_3h": 50.0},
    "severe":   {"amber_1h": 10.0, "red_1h": 22.0, "red_3h": 40.0},
}
# Underpasses found in OpenStreetMap with no flood history yet use moderate thresholds.
THRESHOLDS["unknown"] = dict(THRESHOLDS["moderate"])
SENSITIVITY_LABELS = {
    "severe": "Floods repeatedly",
    "moderate": "Has flooded before",
    "unknown": "No flood history yet",
}
# Per-underpass overrides written by calibrate.py
CALIBRATED_PATH = BASE_DIR / "data" / "calibrated_thresholds.json"
# Dated flood reports (news / traffic police), shown in popups and used by calibrate.py
# /api/reports.csv is only served when this is set; pass it as ?token=... or X-Admin-Token
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "")
# Citizen reports go to Supabase when both are set (needed on Vercel); else local SQLite.
SUPABASE_URL = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "")          # publishable key; see supabase/migrations
# Reporter addresses are stored only as sha256(CLIENT_SALT + address)
CLIENT_SALT = os.getenv("CLIENT_SALT", "local-dev-salt")
EVENTS_PATH = Path(os.getenv("EVENTS_PATH", str(BASE_DIR.parent / "data" / "flood_events.csv")))

REPORT_WINDOW_MIN = 90       # citizen reports older than this are ignored
REPORT_COOLDOWN_MIN = 10     # one report per underpass per client per 10 min
