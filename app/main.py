"""Underpass Watch API + map. Run:  uvicorn app.main:app --reload"""
from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config
from .history import load_flood_history
from .rain import make_source
from .reports import ReportStore, SupabaseReportStore
from .risk import assess

UNDERPASSES = json.loads((config.BASE_DIR / "data" / "underpasses.json").read_text(encoding="utf-8"))["underpasses"]
BY_ID = {u["id"]: u for u in UNDERPASSES}


class ReportIn(BaseModel):
    underpass_id: str
    status: str


def _calibrated() -> dict:
    if config.CALIBRATED_PATH.exists():
        return json.loads(config.CALIBRATED_PATH.read_text(encoding="utf-8"))
    return {}


def thresholds_for(u: dict, calibrated: dict | None = None) -> tuple[dict, str]:
    """(thresholds, where they came from) -- 'calibrated' only for a per-spot override."""
    sens = u.get("sensitivity") if u.get("sensitivity") in config.THRESHOLDS else "moderate"
    t = dict(config.THRESHOLDS[sens])
    own = (_calibrated() if calibrated is None else calibrated).get(u["id"])
    if own:
        t.update(own)
        return t, "calibrated"
    return t, f"default ({sens})"


def client_hash(request: Request) -> str:
    """Salted hash of the reporter's address. Behind Vercel the real address is the
    first x-forwarded-for entry; the raw address is never stored."""
    fwd = request.headers.get("x-forwarded-for", "")
    addr = fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")
    return hashlib.sha256((config.CLIENT_SALT + addr).encode()).hexdigest()[:32]


def create_app(rain_source=None, store: ReportStore | None = None, events_path=None) -> FastAPI:
    app = FastAPI(title="Underpass Watch Bengaluru")
    history = load_flood_history(events_path or config.EVENTS_PATH)
    app.state.history = history
    app.state.rain = rain_source or make_source(config.RAIN_SOURCE, config.RAIN_CACHE_SECONDS)
    if store is None:
        store = (SupabaseReportStore(config.SUPABASE_URL, config.SUPABASE_KEY)
                 if config.SUPABASE_URL and config.SUPABASE_KEY else ReportStore(config.DB_PATH))
    app.state.store = store

    @app.get("/api/underpasses")
    def underpasses():
        return [{**u, "flood_history": history.get(u["id"], [])} for u in UNDERPASSES]

    @app.get("/api/status")
    async def status():
        now = datetime.now(timezone.utc)
        rain_error = None
        try:
            rain = await app.state.rain.readings(UNDERPASSES)
        except Exception as e:                      # never let a rain outage kill the map
            rain, rain_error = {}, f"{type(e).__name__}: {e}"[:200]
        reports_error = None
        try:
            reports = app.state.store.recent(config.REPORT_WINDOW_MIN, now)
        except Exception as e:                      # reports DB down: rain warnings still work
            reports, reports_error = {}, f"{type(e).__name__}: {e}"[:200]
        calibrated = _calibrated()
        items = []
        for u in UNDERPASSES:
            t, t_src = thresholds_for(u, calibrated)
            a = assess(rain.get(u["id"]), t, reports.get(u["id"], []),
                       now, config.REPORT_WINDOW_MIN)
            items.append({**u, "level": a.level, "reasons": a.reasons,
                          "thresholds": t, "threshold_source": t_src,
                          "history": config.SENSITIVITY_LABELS.get(u.get("sensitivity"), ""),
                          "flood_history": history.get(u["id"], []),
                          "rain_1h": a.rain_1h, "rain_3h": a.rain_3h,
                          "forecast_1h": a.forecast_1h,
                          "flooded_reports": a.flooded_reports,
                          "clear_reports": a.clear_reports})
        return {"updated_at": now.isoformat(),
                "rain_source": getattr(app.state.rain, "name", "unknown"),
                "rain_error": rain_error, "reports_error": reports_error, "underpasses": items}

    @app.post("/api/reports", status_code=201)
    def report(body: ReportIn, request: Request):
        if body.underpass_id not in BY_ID:
            raise HTTPException(404, "Unknown underpass")
        if body.status not in ("flooded", "clear"):
            raise HTTPException(422, "status must be 'flooded' or 'clear'")
        if not app.state.store.add(body.underpass_id, body.status, client_hash(request),
                                   config.REPORT_COOLDOWN_MIN):
            raise HTTPException(429, "You already reported this underpass in the last few minutes")
        return {"ok": True}

    @app.get("/api/history/{underpass_id}")
    def flood_history(underpass_id: str):
        u = BY_ID.get(underpass_id)
        if not u:
            raise HTTPException(404, "Unknown underpass")
        t, t_src = thresholds_for(u)
        return {"id": u["id"], "name": u["name"], "sensitivity": u.get("sensitivity"),
                "sensitivity_reasons": u.get("sensitivity_reasons", []),
                "thresholds": t, "threshold_source": t_src,
                "flood_history": history.get(u["id"], []),
                "citizen_reports_30d": app.state.store.counts(underpass_id, 30 * 24 * 60)}

    @app.get("/api/reports.csv")
    def reports_csv(request: Request, token: str = ""):
        """Admin export. Disabled unless ADMIN_TOKEN is set; client addresses are hashed."""
        given = token or request.headers.get("x-admin-token", "")
        if not config.ADMIN_TOKEN or not hmac.compare_digest(given, config.ADMIN_TOKEN):
            raise HTTPException(403, "Admin token required")
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["underpass_id", "underpass_name", "status", "created_at_utc", "client_hash"])
        for uid, status, client, ts in app.state.store.export_rows(with_client=True, token=given):
            w.writerow([uid, BY_ID.get(uid, {}).get("name", ""), status, ts, client[:12]])
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=reports.csv"})

    app.mount("/static", StaticFiles(directory=config.BASE_DIR / "static"), name="static")

    @app.get("/")
    def index():
        return FileResponse(config.BASE_DIR / "static" / "index.html")

    return app


app = create_app()
