"""Tests du flux prepare -> confirm / cancel / expiration 48 h (sans réseau)."""
import json
from datetime import datetime, timedelta, timezone


def test_new_code_format():
    import server
    code = server._new_code()
    assert code.startswith("CONF-")
    assert len(code) == len("CONF-") + 5
    assert all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" for c in code[5:])
    assert server._new_code() != server._new_code()  # unicité pratique


def test_store_pending_et_preview(account):
    import server
    server.init_db()
    code = server._store_pending(account, "send", "client@exemple.fr", "Devis", "Voici le devis.")
    assert code.startswith("CONF-")
    with server.db() as conn:
        row = conn.execute("SELECT * FROM pending_sends WHERE code = ?", (code,)).fetchone()
    assert row["to_addr"] == "client@exemple.fr"
    assert row["kind"] == "send"
    created = datetime.fromisoformat(row["created_at"])
    expires = datetime.fromisoformat(row["expires_at"])
    assert expires - created == timedelta(hours=48)  # expiration 48 h
    apercu = json.loads(server._preview(account, code, "client@exemple.fr", "Devis", "Voici le devis.", ""))
    assert apercu["code"] == code
    assert "CONFIRMATION" in apercu["statut"]
    assert apercu["signature_ajoutee"] is True
    assert "48 heures" in apercu["expire_dans"]
    assert code in apercu["instructions"]


def test_do_confirm_envoie_et_supprime(account_en_base, monkeypatch):
    account = account_en_base
    import server
    server.init_db()
    envoyes = []

    class FauxSMTP:
        def send_message(self, msg):
            envoyes.append(msg)

        def quit(self):
            pass

    monkeypatch.setattr(server, "_smtp", lambda acc: FauxSMTP())
    monkeypatch.setattr(server, "_save_sent_copy", lambda acc, msg: None)
    code = server._store_pending(account, "send", "client@exemple.fr", "Sujet", "Corps")
    resultat = json.loads(server._do_confirm(code))
    assert resultat["statut"] == "ENVOYE"
    assert len(envoyes) == 1
    assert envoyes[0]["To"] == "client@exemple.fr"
    # le pending est consommé
    assert server._pending_list() == []
    # un second confirm sur le même code -> erreur
    assert json.loads(server._do_confirm(code))["statut"] == "ERREUR"


def test_do_cancel(account):
    import server
    server.init_db()
    code = server._store_pending(account, "reply", "a@b.fr", "Re: x", "corps")
    assert json.loads(server._do_cancel(code))["statut"] == "ANNULE"
    assert server._pending_list() == []
    assert json.loads(server._do_cancel(code))["statut"] == "ERREUR"


def test_expiration_48h_purge(account_en_base):
    account = account_en_base
    import server
    server.init_db()
    code = server._store_pending(account, "send", "a@b.fr", "s", "b")
    # vieillissons artificiellement le pending : créé il y a 49 h
    with server.db() as conn:
        conn.execute(
            "UPDATE pending_sends SET created_at = ?, expires_at = ? WHERE code = ?",
            ((datetime.now(timezone.utc) - timedelta(hours=49)).isoformat(),
             (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), code))
    assert server._pending_list() == []  # purgé à la lecture
    with server.db() as conn:
        assert conn.execute("SELECT COUNT(*) c FROM pending_sends WHERE code = ?", (code,)).fetchone()["c"] == 0
    assert json.loads(server._do_confirm(code))["statut"] == "ERREUR"


def test_pending_list_liste_les_attentes(account):
    import server
    server.init_db()
    code = server._store_pending(account, "send", "a@b.fr", "Obj", "Corps")
    pending = server._pending_list()
    assert len(pending) == 1
    assert pending[0]["code"] == code
    assert pending[0]["objet"] == "Obj"
