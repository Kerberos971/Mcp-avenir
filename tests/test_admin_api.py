"""Tests de l'API d'administration : auth, CRUD comptes, /api/pending."""
import json

import pytest
from starlette.testclient import TestClient

ADMIN = {"Authorization": "Bearer test-admin-unitaire"}


@pytest.fixture()
def client():
    # TestClient sans `with` : pas de lifespan MCP (inutile pour l'API admin)
    import server
    server.init_db()
    yield TestClient(server.build_app())


def test_api_sans_auth_401(client):
    assert client.get("/api/accounts").status_code == 401
    assert client.get("/api/pending").status_code == 401


def test_login(client):
    assert client.post("/api/login", json={"password": "mauvais"}).status_code == 401
    r = client.post("/api/login", json={"password": "test-admin-unitaire"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert "admin_token" in r.cookies


def test_crud_comptes(client):
    payload = {
        "label": "avenir",
        "mail_host": "mail.test.o2switch.net",
        "mail_user": "contact@avenir-service.fr",
        "mail_password": "secret",
        "caldav_url": "https://serveur.test.o2switch.net:2080",
        "caldav_user": "contact@avenir-service.fr",
        "caldav_password": "secret",
        "caldav_calendar": "calendar",
        "tz_offset": "-04:00",
        "signature_html": "<p>Avenir</p>",
        "enabled": 1,
    }
    r = client.post("/api/accounts", json=payload, headers=ADMIN)
    assert r.status_code == 200
    assert r.json()["label"] == "avenir"
    assert "mail_password" not in r.json()  # jamais renvoyé en clair
    account_id = r.json()["id"]

    r = client.post("/api/accounts", json=payload, headers=ADMIN)
    assert r.status_code == 409  # label unique

    r = client.get("/api/accounts", headers=ADMIN)
    assert r.status_code == 200
    assert len(r.json()) == 1

    r = client.put(f"/api/accounts/{account_id}", json={"enabled": 0, "tz_offset": "-03:00"}, headers=ADMIN)
    assert r.status_code == 200
    assert r.json()["enabled"] == 0
    assert r.json()["tz_offset"] == "-03:00"

    r = client.delete(f"/api/accounts/{account_id}", headers=ADMIN)
    assert r.status_code == 200
    assert client.get("/api/accounts", headers=ADMIN).json() == []
    assert client.delete(f"/api/accounts/{account_id}", headers=ADMIN).status_code == 404


def test_api_pending_vide_puis_rempli(client, account, monkeypatch):
    import server
    assert client.get("/api/pending", headers=ADMIN).json() == []
    code = server._store_pending(account, "send", "a@b.fr", "Obj", "Corps")
    pending = client.get("/api/pending", headers=ADMIN).json()
    assert len(pending) == 1 and pending[0]["code"] == code
    r = client.post(f"/api/pending/{code}/cancel", headers=ADMIN)
    assert r.status_code == 200
    assert r.json()["statut"] == "ANNULE"
    assert client.get("/api/pending", headers=ADMIN).json() == []


def test_admin_page_html(client):
    r = client.get("/admin")
    assert r.status_code == 200
    assert "MCP Avenir" in r.text
