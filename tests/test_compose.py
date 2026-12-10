"""Tests de construction MIME : multipart/alternative > texte + related > HTML + logo CID."""
import base64


def _structure(msg):
    return msg.get_content_type(), [p.get_content_type() for p in msg.walk()]


def test_compose_sans_signature_sans_logo(account):
    import server
    msg = server._compose(account, "Bonjour", "Sujet test", "client@exemple.fr")
    ctype, parts = _structure(msg)
    assert ctype == "multipart/alternative"
    assert parts == ["multipart/alternative", "text/plain", "text/html"]
    assert msg["To"] == "client@exemple.fr"
    assert msg["Subject"] == "Sujet test"
    assert msg["From"] == account["mail_user"]
    assert msg["Message-ID"]
    assert msg["Date"]


def test_compose_avec_signature(account):
    import server
    msg = server._compose(account, "Corps du mail", "Hello", "a@b.fr", cc="c@d.fr")
    plain = msg.get_body(("plain",)).get_content()
    assert "Corps du mail" in plain
    assert "-- \n" in plain  # séparateur de signature
    assert "Avenir Service" in plain
    assert "0690 00 00 00" in plain
    html = msg.get_body(("html",)).get_content()
    assert "Corps du mail" in html
    assert "Avenir Service" in html
    assert msg["Cc"] == "c@d.fr"


def test_compose_structure_mime_logo_cid(account_avec_logo):
    """Structure exigée : multipart/alternative > text/plain + multipart/related
    > text/html + image/png avec Content-ID: mcp-logo et src="cid:mcp-logo"."""
    import server
    msg = server._compose(account_avec_logo, "Bonjour", "Avec logo", "a@b.fr")
    ctype, parts = _structure(msg)
    assert ctype == "multipart/alternative"
    assert "multipart/related" in parts
    assert "image/png" in parts
    related = msg.get_body(("related",))
    assert related is not None
    html = related.get_body(("html",)).get_content()
    assert 'src="cid:mcp-logo"' in html
    image = next(p for p in related.walk() if p.get_content_type() == "image/png")
    assert image["Content-ID"].strip("<>") == "mcp-logo"
    assert image.get_payload(decode=True) == base64.b64decode(account_avec_logo["logo_base64"])


def test_compose_en_tete_reponse(account):
    import server
    msg = server._compose(account, "Reponse", "Re: Hello", "a@b.fr",
                          in_reply_to="<orig@x>", references="<orig@x>")
    assert msg["In-Reply-To"] == "<orig@x>"
    assert msg["References"] == "<orig@x>"


def test_signature_parts_sans_signature(account):
    import server
    account["signature_html"] = ""
    assert server._signature_parts(account) == ("", "")


def test_signature_parts_logo_ajoute_si_absent(account_avec_logo):
    import server
    _, sig_html = server._signature_parts(account_avec_logo)
    assert 'src="cid:mcp-logo"' in sig_html


def test_signature_parts_logo_deja_present(account_avec_logo):
    import server
    account_avec_logo["signature_html"] = '<p>X</p><img src="cid:mcp-logo">'
    _, sig_html = server._signature_parts(account_avec_logo)
    assert sig_html.count("cid:mcp-logo") == 1  # pas de doublon


def test_truncate():
    import server
    court = server._truncate("abc", "f.txt", 10)
    assert court == "[f.txt]\nabc"
    long = server._truncate("x" * 100, "f.txt", 10)
    assert "100 caractères au total" in long
    assert long.startswith("[f.txt - extrait, 100 caractères au total]\n" + "x" * 10 + "\n")
    assert long.endswith("[...tronqué]")
