"""Tests de l'API d'administration : auth X-Admin-Password, CRUD comptes, /api/pending."""
import pytest
from starlette.testclient import TestClient

ADMIN = {"X-Admin-Password": "test-admin-unitaire"}


@pytest.fixture()
def client():
    # TestClient sans `with` : pas de lifespan MCP (inutile pour l'API admin)
    import server
    yield TestClient(server.app)


def test_api_sans_auth_401(client):
    assert client.get("/api/accounts").status_code == 401
    assert client.get("/api/pending").status_code == 401
    assert client.get("/api/accounts", headers={"X-Admin-Password": "faux"}).status_code == 401


def test_crud_comptes(client):
    payload = {
        "label": "avenir",
        "mail_host": "mail.test.o2switch.net",
        "mail_user": "contact@avenir-service.fr",
        "mail_password": "secret",
        "caldav_url": "https://serveur.test.o2switch.net:2080",
        "caldav_calendar": "calendar",
        "tz_offset": "-04:00",
    }
    r = client.post("/api/accounts", json=payload, headers=ADMIN)
    assert r.status_code == 201
    assert r.json()["ok"] is True

    r = client.post("/api/accounts", json=payload, headers=ADMIN)
    assert r.status_code == 409  # étiquette unique

    r = client.post("/api/accounts", json={"label": "incomplet"}, headers=ADMIN)
    assert r.status_code == 400

    r = client.get("/api/accounts", headers=ADMIN)
    assert r.status_code == 200
    comptes = r.json()
    assert len(comptes) == 1
    assert comptes[0]["label"] == "avenir"
    assert "mail_password" not in comptes[0]  # jamais renvoyé
    account_id = comptes[0]["id"]

    r = client.put(f"/api/accounts/{account_id}", json={"enabled": 0, "signature_html": "<p>Sig</p>"}, headers=ADMIN)
    assert r.status_code == 200
    r = client.get("/api/accounts", headers=ADMIN)
    assert r.json()[0]["enabled"] == 0
    assert r.json()[0]["signature_html"] == "<p>Sig</p>"

    r = client.put(f"/api/accounts/{account_id}", json={}, headers=ADMIN)
    assert r.status_code == 400  # rien à mettre à jour

    r = client.delete(f"/api/accounts/{account_id}", headers=ADMIN)
    assert r.json()["ok"] is True
    assert client.get("/api/accounts", headers=ADMIN).json() == []


def test_api_pending_liste_et_annule(client, account_en_base, pas_de_reseau):
    import server
    assert client.get("/api/pending", headers=ADMIN).json() == []
    code = server._store_pending(account_en_base, "send", "a@b.fr", "Obj", "Corps")
    pending = client.get("/api/pending", headers=ADMIN).json()
    assert len(pending) == 1
    assert pending[0]["code"] == code
    assert pending[0]["body"] == "Corps"
    r = client.post(f"/api/pending/{code}/cancel", headers=ADMIN)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert client.get("/api/pending", headers=ADMIN).json() == []
    r = client.post(f"/api/pending/{code}/cancel", headers=ADMIN)
    assert r.json()["ok"] is False  # déjà annulé


def test_admin_page_html(client):
    r = client.get("/admin")
    assert r.status_code == 200
    assert "Avenir Service" in r.text
    assert "X-Admin-Password" in r.text  # la page envoie bien l'en-tête attendu


def test_middleware_headers_latin1(monkeypatch):
    """Un mot de passe accentué (octet latin-1, ex. 0xf9='ù') ne doit pas crasher le middleware."""
    import asyncio
    import server
    called = {}

    async def dummy_app(scope, receive, send):
        called["ok"] = True

    mdw = server.AuthASGIMiddleware(app=dummy_app)
    monkeypatch.setattr(server, "ADMIN_PASSWORD", "motdepasseù")
    scope = {"type": "http", "path": "/api/pending",
             "headers": [(b"x-admin-password", "motdepasseù".encode("latin-1"))]}
    asyncio.run(mdw(scope, None, None))
    assert called.get("ok") is True  # auth OK -> downstream appelé (pas de 500)
