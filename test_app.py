"""Smoke test: auth boundary + CRUD + audit. Run: pytest (or python test_app.py)."""
import os
import tempfile

os.environ["API_TOKEN"] = "secret123"
os.environ["DATA_DIR"] = tempfile.mkdtemp()

from fastapi.testclient import TestClient  # noqa: E402

import app as appmod  # noqa: E402

client = TestClient(appmod.app)
AUTH = {"Authorization": "Bearer secret123"}


def test_api_requires_token():
    assert client.get("/api/assets").status_code == 401
    assert client.get("/api/assets", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = client.get("/api/assets", headers={"Authorization": "Bearer wrong"})
    assert r.headers["content-type"].startswith("application/json")  # real JSON 401, no HTML


def test_crud_and_audit():
    payload = {"kind": "laptop", "name": "MacBook Pro", "identifier": "C02X",
               "assigned_to": "toyin", "status": "in_use"}
    r = client.post("/api/assets", json=payload, headers=AUTH)
    assert r.status_code == 201
    aid = r.json()["id"]

    assert client.get(f"/api/assets/{aid}", headers=AUTH).json()["name"] == "MacBook Pro"

    r = client.put(f"/api/assets/{aid}", json={**payload, "status": "retired"}, headers=AUTH)
    assert r.json()["status"] == "retired"

    assert client.get("/api/assets?q=MacBook", headers=AUTH).json()[0]["id"] == aid
    assert client.get("/api/stats", headers=AUTH).json()["total"] == 1

    assert client.delete(f"/api/assets/{aid}", headers=AUTH).status_code == 204
    assert client.get(f"/api/assets/{aid}", headers=AUTH).status_code == 404

    # background audit ran on every change (create+update+delete = 3 lines)
    lines = appmod.AUDIT_LOG.read_text().splitlines()
    assert len(lines) == 3


def test_pages_and_health_and_export():
    assert client.get("/").status_code == 200
    assert client.get("/assets").status_code == 200
    assert client.get("/assets/new").status_code == 200
    h = client.get("/healthz").json()
    assert h["status"] == "ok" and "assets" in h
    csv = client.get("/export.csv")
    assert csv.headers["content-disposition"] == "attachment; filename=assets.csv"
    assert csv.text.startswith("id,kind,name")


if __name__ == "__main__":
    test_api_requires_token()
    test_crud_and_audit()
    test_pages_and_health_and_export()
    print("OK")
