import os
import sys
import tempfile

# variables d'environnement de test AVANT d'importer le serveur
os.environ["MCP_TOKEN"] = "test-token-unitaire"
os.environ["ADMIN_PASSWORD"] = "test-admin-unitaire"
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="mcp-test-")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest


@pytest.fixture(autouse=True)
def _base_propre():
    """Base SQLite nettoyée avant chaque test (pas de réseau)."""
    import server
    server.init_db()
    with server.db() as conn:
        conn.execute("DELETE FROM pending_sends")
        conn.execute("DELETE FROM account_shares")
        conn.execute("DELETE FROM accounts")
        conn.execute("DELETE FROM users WHERE is_admin = 0")
    yield


def inserer_compte(account):
    """Insère le compte factice dans la base et synchronise account['id']."""
    import server
    cols = list(account.keys())
    with server.db() as conn:
        cur = conn.execute(
            f"INSERT INTO accounts ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
            [account[c] for c in cols])
        account["id"] = cur.lastrowid
    return account


@pytest.fixture()
def account():
    """Compte factice (dict suffisant : le code n'accède qu'avec acc['champ'])."""
    return {
        "id": 1,
        "label": "avenir",
        "mail_host": "mail.test.o2switch.net",
        "mail_user": "contact@avenir-service.fr",
        "mail_password": "secret",
        "caldav_url": "https://serveur.test.o2switch.net:2080",
        "caldav_user": "contact@avenir-service.fr",
        "caldav_password": "secret",
        "caldav_calendar": "calendar",
        "tz_offset": "-04:00",
        "signature_html": "<p><b>Avenir Service</b><br>0690 00 00 00</p>",
        "logo_base64": None,
        "logo_mime": "",
        "enabled": 1,
    }


@pytest.fixture()
def account_en_base(account):
    return inserer_compte(account)


@pytest.fixture()
def account_avec_logo(account):
    import base64
    # PNG 1x1 transparent
    png = base64.b64encode(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d494844520000000100000001080600000"
            "01f15c4890000000d49444154789c626001000000ffff030000060005"
            "57bfabd40000000049454e44ae426082"
        )
    ).decode()
    account["logo_base64"] = png
    account["logo_mime"] = "image/png"
    return account


@pytest.fixture()
def pas_de_reseau(monkeypatch):
    """Bloque tout accès réseau : _imap / _smtp lèvent immédiatement."""
    import server
    def _interdit(*a, **k):
        raise RuntimeError("réseau interdit pendant les tests")
    monkeypatch.setattr(server, "_imap", _interdit)
    monkeypatch.setattr(server, "_smtp", _interdit)
