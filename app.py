"""Asset Tracker — internal FastAPI tool for tracking laptops and licenses."""
import csv
import io
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    HTTPException,
    Request,
)
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

DATA_DIR = Path(os.environ.get("DATA_DIR", "./data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "assets.db"
AUDIT_LOG = DATA_DIR / "audit.log"
API_TOKEN = os.environ.get("API_TOKEN")  # required for /api/ routes

app = FastAPI(title="Asset Tracker")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


# ---------- storage (stdlib sqlite3, no ORM) ----------
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                kind TEXT NOT NULL CHECK (kind IN ('laptop','license')),
                name TEXT NOT NULL,
                identifier TEXT NOT NULL,
                assigned_to TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'available',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )


init_db()


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_audit(action: str, detail: str) -> None:
    # ponytail: plain append-only text log, swap for structured logging if it grows
    with AUDIT_LOG.open("a") as f:
        f.write(f"{now()}\t{action}\t{detail}\n")


def row_to_dict(row: sqlite3.Row) -> dict:
    return dict(row)


# ---------- validation at the trust boundary ----------
class AssetIn(BaseModel):
    kind: Literal["laptop", "license"]
    name: str = Field(min_length=1, max_length=200)
    identifier: str = Field(min_length=1, max_length=200)
    assigned_to: str = Field(default="", max_length=200)
    status: str = Field(default="available", max_length=50)
    notes: str = Field(default="", max_length=1000)


# ---------- auth: real 401 JSON on missing/wrong Bearer token ----------
_bearer = HTTPBearer(auto_error=False)


def require_token(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> None:
    if not API_TOKEN:
        raise HTTPException(status_code=503, detail="API_TOKEN not configured")
    if creds is None or creds.credentials != API_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid or missing bearer token")


# ==================== JSON API (/api/, token-protected) ====================
from fastapi import APIRouter  # noqa: E402

api = APIRouter(prefix="/api", dependencies=[Depends(require_token)])


@api.get("/assets")
def list_assets(q: str = "") -> list[dict]:
    with db() as conn:
        if q:
            like = f"%{q}%"
            rows = conn.execute(
                """SELECT * FROM assets
                   WHERE name LIKE ? OR identifier LIKE ? OR assigned_to LIKE ?
                   ORDER BY updated_at DESC""",
                (like, like, like),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM assets ORDER BY updated_at DESC").fetchall()
    return [row_to_dict(r) for r in rows]


@api.get("/assets/{asset_id}")
def get_asset(asset_id: int) -> dict:
    with db() as conn:
        row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return row_to_dict(row)


@api.post("/assets", status_code=201)
def create_asset(asset: AssetIn, bg: BackgroundTasks) -> dict:
    ts = now()
    with db() as conn:
        cur = conn.execute(
            """INSERT INTO assets
               (kind,name,identifier,assigned_to,status,notes,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?)""",
            (asset.kind, asset.name, asset.identifier, asset.assigned_to,
             asset.status, asset.notes, ts, ts),
        )
        new_id = cur.lastrowid
        row = conn.execute("SELECT * FROM assets WHERE id=?", (new_id,)).fetchone()
    bg.add_task(write_audit, "create", f"asset={new_id} {asset.kind} {asset.name}")
    return row_to_dict(row)


@api.put("/assets/{asset_id}")
def update_asset(asset_id: int, asset: AssetIn, bg: BackgroundTasks) -> dict:
    with db() as conn:
        exists = conn.execute("SELECT id FROM assets WHERE id=?", (asset_id,)).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="Asset not found")
        conn.execute(
            """UPDATE assets SET
               kind=?,name=?,identifier=?,assigned_to=?,status=?,notes=?,updated_at=?
               WHERE id=?""",
            (asset.kind, asset.name, asset.identifier, asset.assigned_to,
             asset.status, asset.notes, now(), asset_id),
        )
        row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    bg.add_task(write_audit, "update", f"asset={asset_id} {asset.kind} {asset.name}")
    return row_to_dict(row)


@api.delete("/assets/{asset_id}", status_code=204)
def delete_asset(asset_id: int, bg: BackgroundTasks) -> None:
    with db() as conn:
        cur = conn.execute("DELETE FROM assets WHERE id=?", (asset_id,))
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Asset not found")
    bg.add_task(write_audit, "delete", f"asset={asset_id}")


@api.get("/stats")
def stats() -> dict:
    with db() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM assets").fetchone()["c"]
        by_kind = {
            r["kind"]: r["c"]
            for r in conn.execute("SELECT kind, COUNT(*) c FROM assets GROUP BY kind")
        }
        by_status = {
            r["status"]: r["c"]
            for r in conn.execute("SELECT status, COUNT(*) c FROM assets GROUP BY status")
        }
    return {"total": total, "by_kind": by_kind, "by_status": by_status}


app.include_router(api)


# ==================== server-rendered pages (no token) ====================
def _all_assets(q: str = "") -> list[dict]:
    with db() as conn:
        if q:
            like = f"%{q}%"
            rows = conn.execute(
                """SELECT * FROM assets
                   WHERE name LIKE ? OR identifier LIKE ? OR assigned_to LIKE ?
                   ORDER BY updated_at DESC""",
                (like, like, like),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM assets ORDER BY updated_at DESC").fetchall()
    return [row_to_dict(r) for r in rows]


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    recent = _all_assets()[:10]
    return templates.TemplateResponse(
        "dashboard.html",
        {"request": request, "stats": stats(), "recent": recent, "token": API_TOKEN or ""},
    )


@app.get("/assets", response_class=HTMLResponse)
def assets_page(request: Request, q: str = ""):
    return templates.TemplateResponse(
        "assets.html",
        {"request": request, "assets": _all_assets(q), "q": q, "token": API_TOKEN or ""},
    )


@app.get("/assets/new", response_class=HTMLResponse)
def new_asset_page(request: Request):
    return templates.TemplateResponse(
        "form.html", {"request": request, "asset": None, "token": API_TOKEN or ""}
    )


@app.get("/assets/{asset_id}/edit", response_class=HTMLResponse)
def edit_asset_page(request: Request, asset_id: int):
    with db() as conn:
        row = conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Asset not found")
    return templates.TemplateResponse(
        "form.html",
        {"request": request, "asset": row_to_dict(row), "token": API_TOKEN or ""},
    )


# ---------- CSV export (streamed download) ----------
@app.get("/export.csv")
def export_csv():
    def rows():
        buf = io.StringIO()
        writer = csv.writer(buf)
        cols = ["id", "kind", "name", "identifier", "assigned_to",
                "status", "notes", "created_at", "updated_at"]
        writer.writerow(cols)
        yield buf.getvalue()
        buf.seek(0), buf.truncate(0)
        with db() as conn:
            for r in conn.execute("SELECT * FROM assets ORDER BY id"):
                writer.writerow([r[c] for c in cols])
                yield buf.getvalue()
                buf.seek(0), buf.truncate(0)

    return StreamingResponse(
        rows(),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=assets.csv"},
    )


# ---------- health ----------
@app.get("/healthz")
def healthz() -> dict:
    with db() as conn:
        count = conn.execute("SELECT COUNT(*) c FROM assets").fetchone()["c"]
    return {"status": "ok", "assets": count}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
