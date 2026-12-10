"""Tests d'intégration contre le pseudo-serveur o2switch (tests/mock_o2switch.py).
Aucun réseau externe : IMAP/SMTP TLS auto-signé en local, CalDAV en HTTP local.
"""
import json
import imaplib
import smtplib

import pytest

from tests.mock_o2switch import start_mock, STATE

IMAP_PORT = 1993
SMTP_PORT = 1465
CALDAV_PORT = 12080


@pytest.fixture(scope="module")
def monkeypatch_module():
    from _pytest.monkeypatch import MonkeyPatch
    mp = MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def mock_server(monkeypatch_module):
    """Pseudo-serveur démarré une fois pour tout le module ; ports patchés globalement."""
    import server
    handle = start_mock(IMAP_PORT, SMTP_PORT, CALDAV_PORT)
    orig_imap, orig_smtp = imaplib.IMAP4_SSL, smtplib.SMTP_SSL
    monkeypatch_module.setattr(server.imaplib, "IMAP4_SSL",
                               lambda host, port=993, **kw: orig_imap(host, IMAP_PORT, **kw))
    monkeypatch_module.setattr(server.smtplib, "SMTP_SSL",
                               lambda host, port=465, **kw: orig_smtp(host, SMTP_PORT, **kw))
    return handle


@pytest.fixture()
def mock(mock_server, account_en_base):
    """Compte pointant vers le mock + état remis à zéro."""
    import server
    account_en_base["mail_host"] = "127.0.0.1"
    account_en_base["caldav_url"] = f"http://127.0.0.1:{CALDAV_PORT}"
    with server.db() as conn:
        conn.execute("UPDATE accounts SET mail_host = ?, caldav_url = ? WHERE id = ?",
                     ("127.0.0.1", account_en_base["caldav_url"], account_en_base["id"]))
    with STATE.lock:
        STATE.appended.clear()
        STATE.sent.clear()
        STATE.events.clear()
    return mock_server


def test_list_et_read_emails_via_mock_imap(mock):
    import server
    emails = json.loads(server.list_emails(account="avenir"))
    assert len(emails) == 2
    assert any("devis" in e["subject"].lower() for e in emails)
    full = json.loads(server.read_email(1, account="avenir"))
    assert "chiffrer" in full["body"]
    assert full["From"] == "client@exemple.fr"


def test_prepare_confirm_via_mock_smtp_et_imap(mock):
    import server
    apercu = json.loads(server.prepare_send("client@exemple.fr", "Re: Devis", "Voici le devis.", account="avenir"))
    code = apercu["code"]
    assert code.startswith("CONF-")
    # brouillon déposé dans le dossier Brouillons du mock
    assert any(folder == "Brouillons" for folder, _, _ in STATE.appended)
    resultat = server.confirm_send(code, account="avenir")
    assert "envoyé" in resultat
    # le mock SMTP a bien reçu le message, avec signature
    assert len(STATE.sent) == 1
    raw = STATE.sent[0].decode(errors="replace")
    assert "To: client@exemple.fr" in raw
    assert "Avenir Service" in raw
    # archivé dans Envoyés (best-effort)
    assert any(folder == "Envoyés" for folder, _, _ in STATE.appended)
    # pending consommé
    assert json.loads(server.list_pending(account="avenir")) == []


def test_prepare_reply_via_mock(mock):
    import server
    apercu = json.loads(server.prepare_reply(1, "Merci !", account="avenir"))
    assert apercu["objet"].startswith("Re: ")
    assert apercu["a"] == "client@exemple.fr"
    code = apercu["code"]
    server.cancel_send(code)
    assert json.loads(server.list_pending(account="avenir")) == []


def test_create_et_list_events_via_mock_caldav(mock):
    import server
    out = server.create_event("RDV client", "2026-12-15 10:00", "2026-12-15 11:00",
                              account="avenir", location="Bureau")
    assert "créé" in out
    assert len(STATE.events) == 1
    events = json.loads(server.list_events("2026-12-01", "2026-12-31", account="avenir"))
    assert len(events) == 1
    assert events[0]["summary"] == "RDV client"
