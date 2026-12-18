"""Tests de la restriction par utilisateur : tokens, partage de comptes, admin."""
import json

import pytest
from starlette.testclient import TestClient

ADMIN = {"X-Admin-Password": "test-admin-unitaire"}


@pytest.fixture()
def client():
    import server
    yield TestClient(server.app)


def _creer_user(label="melodie"):
    import server
    token = "tok-" + label
    with server.db() as conn:
        conn.execute("INSERT INTO users (label, token, is_admin, enabled) VALUES (?, ?, 0, 1)",
                     (label, token))
        return conn.execute("SELECT * FROM users WHERE label = ?", (label,)).fetchone()


def test_admin_seedé_depuis_mcp_token():
    import server
    user = server.user_for_token("test-token-unitaire")
    assert user is not None and user["is_admin"] == 1 and user["label"] == "admin"
    assert server.user_for_token("mauvais-token") is None


def test_get_account_filtré_par_partage(account_en_base):
    import server
    account = account_en_base
    melodie = _creer_user("melodie")
    luc = _creer_user("luc")
    # aucun partage -> aucun compte visible
    for u in (melodie, luc):
        try:
            server.get_account(None, u)
            assert False, "doit lever RuntimeError"
        except RuntimeError as e:
            assert "partagé" in str(e)
    # partage avec melodie seulement
    with server.db() as conn:
        conn.execute("INSERT INTO account_shares (account_id, user_id) VALUES (?, ?)",
                     (account["id"], melodie["id"]))
    assert server.get_account(None, melodie)["label"] == "avenir"
    assert server.get_account("avenir", melodie)["label"] == "avenir"
    try:
        server.get_account("avenir", luc)
        assert False, "luc n'a pas le partage"
    except RuntimeError:
        pass
    # le super-admin voit tout sans partage
    admin = server.user_for_token("test-token-unitaire")
    assert server.get_account("avenir", admin)["label"] == "avenir"


def test_list_accounts_et_pending_filtrés(account_en_base, pas_de_reseau):
    import server
    melodie = _creer_user("melodie")
    with server.db() as conn:
        conn.execute("INSERT INTO account_shares (account_id, user_id) VALUES (?, ?)",
                     (account_en_base["id"], melodie["id"]))
    server._store_pending(account_en_base, "send", "a@b.fr", "Obj", "Corps")
    # admin voit le pending
    assert len(json.loads(server.list_pending())) == 1
    # melodie aussi (compte partagé)
    server._current_user.set(melodie)
    try:
        assert [a["label"] for a in json.loads(server.list_accounts())] == ["avenir"]
        assert len(json.loads(server.list_pending())) == 1
        # luc ne voit rien
        luc = _creer_user("luc")
        server._current_user.set(luc)
        assert json.loads(server.list_accounts()) == []
        assert json.loads(server.list_pending()) == []
    finally:
        server._current_user.set(None)


def test_mcp_rejette_token_inconnu(client):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    headers={"Authorization": "Bearer inconnu",
                             "Accept": "application/json, text/event-stream"})
    assert r.status_code == 401


def test_api_users_crud(client):
    # liste : admin seedé présent, sans token
    users = client.get("/api/users", headers=ADMIN).json()
    assert any(u["label"] == "admin" and u["is_admin"] == 1 for u in users)
    assert all("token" not in u for u in users)
    # création -> token renvoyé une fois
    r = client.post("/api/users", json={"label": "melodie"}, headers=ADMIN)
    assert r.status_code == 201
    token = r.json()["token"]
    assert len(token) == 48
    assert client.post("/api/users", json={"label": "melodie"}, headers=ADMIN).status_code == 409
    uid = [u for u in client.get("/api/users", headers=ADMIN).json() if u["label"] == "melodie"][0]["id"]
    # le token fonctionne pour résoudre un user
    import server
    assert server.user_for_token(token)["label"] == "melodie"
    # régénération
    r = client.post(f"/api/users/{uid}/regenerate", headers=ADMIN)
    assert r.json()["token"] != token
    # désactivation -> token invalide
    client.put(f"/api/users/{uid}", json={"enabled": 0}, headers=ADMIN)
    assert server.user_for_token(r.json()["token"]) is None
    # super-admin protégé
    admin_id = [u for u in client.get("/api/users", headers=ADMIN).json() if u["is_admin"] == 1][0]["id"]
    assert client.delete(f"/api/users/{admin_id}", headers=ADMIN).status_code == 400
    assert client.post(f"/api/users/{admin_id}/regenerate", headers=ADMIN).status_code == 400
    # suppression user simple + de ses partages
    assert client.delete(f"/api/users/{uid}", headers=ADMIN).json()["ok"] is True
    # auth requise
    assert client.get("/api/users").status_code == 401


def test_api_shares(client, account_en_base):
    r = client.post("/api/users", json={"label": "melodie"}, headers=ADMIN)
    uid = [u for u in client.get("/api/users", headers=ADMIN).json() if u["label"] == "melodie"][0]["id"]
    aid = account_en_base["id"]
    r = client.put(f"/api/accounts/{aid}/shares", json={"user_ids": [uid]}, headers=ADMIN)
    assert r.json()["ok"] is True
    shares = client.get(f"/api/accounts/{aid}/shares", headers=ADMIN).json()
    assert [s["label"] for s in shares] == ["melodie"]
    # remplacement du partage
    client.put(f"/api/accounts/{aid}/shares", json={"user_ids": []}, headers=ADMIN)
    assert client.get(f"/api/accounts/{aid}/shares", headers=ADMIN).json() == []
    assert client.put("/api/accounts/9999/shares", json={"user_ids": []}, headers=ADMIN).status_code == 404
    assert client.get(f"/api/accounts/{aid}/shares").status_code == 401
