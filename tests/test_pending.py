"""Tests du flux prepare -> confirm / cancel / expiration 48 h (sans réseau)."""
import json
from datetime import datetime, timedelta


def test_new_code_format():
    import server
    code = server._new_code()
    assert code.startswith("CONF-")
    assert len(code) == len("CONF-") + 5
    assert all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" for c in code[5:])
    assert server._new_code() != server._new_code()  # unicité pratique


def test_store_pending_expiration_48h(account):
    import server
    code = server._store_pending(account, "send", "client@exemple.fr", "Devis", "Voici le devis.")
    assert code.startswith("CONF-")
    with server.db() as conn:
        row = conn.execute("SELECT * FROM pending_sends WHERE code = ?", (code,)).fetchone()
    assert row["to_addr"] == "client@exemple.fr"
    assert row["kind"] == "send"
    created = datetime.fromisoformat(row["created_at"])
    expires = datetime.fromisoformat(row["expires_at"])
    assert expires - created == timedelta(hours=48)  # expiration 48 h


def test_prepare_send_retourne_apercu_avec_code(account_en_base, pas_de_reseau):
    import server
    apercu = json.loads(server.prepare_send("client@exemple.fr", "Devis", "Voici le devis.", account="avenir"))
    assert "CONFIRMATION" in apercu["statut"]
    assert apercu["code"].startswith("CONF-")
    assert apercu["compte"] == "avenir"
    assert apercu["a"] == "client@exemple.fr"
    assert apercu["signature_ajoutee"] is True
    assert "48 heures" in apercu["expire_dans"]
    assert apercu["code"] in apercu["instructions"]
    # le pending est bien enregistré et listé
    pending = json.loads(server.list_pending())
    assert len(pending) == 1
    assert pending[0]["code"] == apercu["code"]
    assert pending[0]["label"] == "avenir"


def test_confirm_send_envoie_et_consomme(account_en_base, monkeypatch, pas_de_reseau):
    import server
    envoyes = []

    class FauxSMTP:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def send_message(self, msg):
            envoyes.append(msg)

    monkeypatch.setattr(server, "_smtp", lambda acc: FauxSMTP())
    code = json.loads(server.prepare_send("client@exemple.fr", "Sujet", "Corps", account="avenir"))["code"]
    resultat = server.confirm_send(code, account="avenir")
    assert "envoyé" in resultat
    assert len(envoyes) == 1
    assert envoyes[0]["To"] == "client@exemple.fr"
    assert json.loads(server.list_pending()) == []  # consommé
    # un second confirm sur le même code -> introuvable
    assert "Aucun envoi en attente" in server.confirm_send(code, account="avenir")


def test_confirm_send_code_expire(account_en_base, pas_de_reseau):
    import server
    code = json.loads(server.prepare_send("a@b.fr", "s", "b", account="avenir"))["code"]
    # vieillissons artificiellement le pending au-delà de 48 h
    with server.db() as conn:
        conn.execute("UPDATE pending_sends SET expires_at = ? WHERE code = ?",
                     ("2000-01-01T00:00:00", code))
    resultat = server.confirm_send(code, account="avenir")
    assert "expiré" in resultat
    assert json.loads(server.list_pending()) == []  # purgé


def test_cancel_send(account_en_base, pas_de_reseau):
    import server
    code = json.loads(server.prepare_send("a@b.fr", "s", "b", account="avenir"))["code"]
    assert "annulé" in server.cancel_send(code)
    assert json.loads(server.list_pending()) == []
    assert "Aucun envoi en attente" in server.cancel_send(code)
