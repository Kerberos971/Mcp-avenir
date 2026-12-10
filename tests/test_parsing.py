"""Tests des fonctions pures : _parse_date, _find_folder, décodage, extraction pièces jointes."""
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage


def test_parse_date_formats():
    import server
    tz = server.local_tz("-04:00")
    d1 = server._parse_date("2026-01-15 14:30", tz)
    assert (d1.year, d1.month, d1.day, d1.hour, d1.minute) == (2026, 1, 15, 14, 30)
    assert d1.tzinfo == tz
    d2 = server._parse_date("2026-01-15", tz)
    assert (d2.hour, d2.minute) == (0, 0)


def test_parse_date_invalide():
    import server
    try:
        server._parse_date("15/01/2026", timezone.utc)
        assert False, "doit lever ValueError"
    except ValueError as e:
        assert "YYYY-MM-DD" in str(e)


def test_local_tz():
    import server
    assert server.local_tz("+02:00") == timezone(timedelta(hours=2))
    assert server.local_tz("-04:00") == timezone(-timedelta(hours=4))
    assert server.local_tz("bidon") == timezone.utc
    assert server.local_tz("+0530") == timezone(timedelta(hours=5, minutes=30))


class FauxIMAP:
    """IMAP factice : ne sert que _find_folder."""

    def __init__(self, dossiers):
        self.dossiers = dossiers

    def list(self):
        data = [f'(\\HasNoChildren) "/" "{d}"'.encode() for d in self.dossiers]
        return "OK", data


def test_find_folder_noms_francais_et_anglais():
    import server
    imap = FauxIMAP(["INBOX", "Brouillons", "Envoyés", "Archives"])
    assert server._find_folder(imap, ("draft", "brouillon")) == "Brouillons"
    assert server._find_folder(imap, ("sent", "envoy")) == "Envoyés"
    imap2 = FauxIMAP(["INBOX", "Drafts", "Sent"])
    assert server._find_folder(imap2, ("draft", "brouillon")) == "Drafts"
    assert server._find_folder(imap2, ("sent", "envoy")) == "Sent"


def test_find_folder_non_trouve():
    import server
    imap = FauxIMAP(["INBOX"])
    assert server._find_folder(imap, ("draft", "brouillon")) == ""


def test_decode_hdr_et_body_to_text():
    import server
    from email.header import Header
    assert server._decode_hdr(None) == ""
    assert server._decode_hdr("=?utf-8?b?w6ltaQ==?=") == "émi"
    msg = EmailMessage()
    msg.set_content("Bonjour le monde")
    assert "Bonjour le monde" in server._body_to_text(msg)
    msg2 = EmailMessage()
    msg2.add_alternative("<p>Bonjour <b>HTML</b></p>", subtype="html")
    assert "Bonjour\nHTML" in server._body_to_text(msg2)


def _message_avec_pieces():
    msg = EmailMessage()
    msg["From"] = "exp@x.fr"
    msg["Subject"] = "PJ"
    msg.set_content("corps")
    msg.add_attachment(b"contenu csv", maintype="text", subtype="csv", filename="data.csv")
    msg.add_attachment(b"%PDF-1.4 fake", maintype="application", subtype="pdf", filename="doc.pdf")
    return msg


class FauxIMAPMessage:
    def __init__(self, raw):
        self.raw = raw

    def select(self, *a, **k):
        pass

    def uid(self, commande, *args):
        if commande == "fetch":
            return "OK", [(b"1", self.raw)]
        return "OK", [b""]

    def logout(self):
        pass


def test_read_attachment_par_nom_et_position(monkeypatch, account_en_base):
    import email
    from email import policy
    import server
    msg = _message_avec_pieces()
    raw = msg.as_bytes()
    monkeypatch.setattr(server, "_imap", lambda acc: FauxIMAPMessage(raw))
    out_csv = server.read_attachment(1, "data.csv", account="avenir")
    assert "contenu csv" in out_csv
    out_pdf = server.read_attachment(1, "2", account="avenir")  # position 2 = doc.pdf
    assert "doc.pdf" in out_pdf  # pdf factice illisible -> message d'erreur propre
    out_ko = server.read_attachment(1, "inexistant.txt", account="avenir")
    assert "introuvable" in out_ko and "data.csv" in out_ko
