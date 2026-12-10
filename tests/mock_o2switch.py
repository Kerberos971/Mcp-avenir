"""Pseudo-serveur o2switch (IMAP 993 / SMTP 465 / CalDAV 2080) pour les tests
d'intégration et les démos locales. Certificat TLS auto-signé (les clients
imaplib/smtplib de server.py n'activent pas la vérification de certificat).

Usage autonome :  python tests/mock_o2switch.py [--imap-port N] [--smtp-port N] [--caldav-port N]
"""
import argparse
import base64
import email
import re
import socket
import ssl
import subprocess
import tempfile
import threading
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def _self_signed_cert():
    d = tempfile.mkdtemp(prefix="mock-cert-")
    crt, key = f"{d}/cert.pem", f"{d}/key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-keyout", key, "-out", crt, "-days", "2",
                    "-subj", "/CN=localhost"], check=True, capture_output=True)
    return crt, key


def _imap_utf7_decode(name: str) -> str:
    """Décode un nom de dossier IMAP (UTF-7 modifié) -> Unicode."""
    import base64
    if not name.startswith("&"):
        return name.replace("&-", "&")
    b64 = name[1:].rstrip("-").replace(",", "/")
    b64 += "=" * (-len(b64) % 4)
    return base64.b64decode(b64).decode("utf-16-be")


def _canned_message(uid):
    msg = EmailMessage()
    msg["From"] = "client@exemple.fr"
    msg["To"] = "contact@avenir-service.fr"
    msg["Subject"] = f"Demande de devis n°{uid}"
    msg["Message-ID"] = f"<msg-{uid}@exemple.fr>"
    msg["Date"] = "Mon, 08 Dec 2026 10:00:00 -0400"
    msg.set_content(f"Bonjour, pouvez-vous me chiffrer une intervention ? (msg {uid})")
    return msg.as_bytes()


MESSAGES = {1: _canned_message(1), 2: _canned_message(2)}
FOLDERS = ["INBOX", "Brouillons", "Envoyés"]


class MockState:
    def __init__(self):
        self.lock = threading.Lock()
        self.appended = []   # (folder, flags, raw)
        self.sent = []       # raw messages reçus par SMTP
        self.events = {}     # href -> ics


STATE = MockState()


# ------------------------------------------------------------------ IMAP mock

class IMAPSession(threading.Thread):
    def __init__(self, conn):
        super().__init__(daemon=True)
        self.conn = conn
        self.f = conn.makefile("rb")

    def send(self, line):
        self.conn.sendall(line.encode() + b"\r\n")

    def run(self):
        self.send("* OK pseudo-IMAP o2switch prêt")
        while True:
            line = self.f.readline()
            if not line:
                return
            parts = line.decode(errors="replace").strip().split(" ", 2)
            if len(parts) < 2:
                continue
            tag, cmd = parts[0], parts[1].upper()
            rest = parts[2] if len(parts) > 2 else ""
            if cmd == "LOGIN":
                self.send(f"{tag} OK LOGIN accepté")
            elif cmd == "CAPABILITY":
                self.send("* CAPABILITY IMAP4rev1 UIDPLUS")
                self.send(f"{tag} OK CAPABILITY")
            elif cmd == "LIST":
                for folder in FOLDERS:
                    self.send(f'* LIST (\\HasNoChildren) "/" "{folder}"')
                self.send(f"{tag} OK LIST")
            elif cmd == "SELECT" or cmd == "EXAMINE":
                self.send(f"* {len(MESSAGES)} EXISTS")
                self.send("* 0 RECENT")
                self.send(f"{tag} OK [UIDVALIDITY 1] SELECT")
            elif cmd == "UID":
                sub = rest.split(" ", 1)
                action = sub[0].upper()
                args = sub[1] if len(sub) > 1 else ""
                if action == "SEARCH":
                    self.send("* SEARCH " + " ".join(str(u) for u in MESSAGES))
                    self.send(f"{tag} OK SEARCH")
                elif action == "FETCH":
                    uid = args.split(" ")[0].strip("b'\"")
                    raw = MESSAGES.get(int(uid), b"")
                    self.send(f"* {uid} FETCH (UID {uid} RFC822 {{{len(raw)}}}")
                    self.conn.sendall(raw + b"\r\n")
                    self.send(f"{tag} OK FETCH")
                elif action == "STORE":
                    uid = args.split(" ")[0].strip("b'\"")
                    self.send(f"* {uid} FETCH (FLAGS (\\Seen))")
                    self.send(f"{tag} OK STORE")
                else:
                    self.send(f"{tag} OK")
            elif cmd == "APPEND":
                m = re.search(r"\{(\d+)\}\s*$", rest)
                folder = _imap_utf7_decode(rest.split()[0].strip('"')) if rest.split() else "INBOX"
                if m:
                    n = int(m.group(1))
                    self.send("+ Ready for literal data")  # continuation IMAP
                    raw = self.f.read(n)
                    self.f.read(2)  # CRLF
                    with STATE.lock:
                        STATE.appended.append((folder, rest, raw))
                    self.send(f"{tag} OK APPEND")
                else:
                    self.send(f"{tag} BAD APPEND sans littéral")
            elif cmd == "LOGOUT":
                self.send(f"* BYE déconnexion")
                self.send(f"{tag} OK LOGOUT")
                return
            else:
                self.send(f"{tag} OK {cmd}")


def run_imap(port, cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(5)
    while True:
        conn, _ = srv.accept()
        IMAPSession(ctx.wrap_socket(conn, server_side=True)).start()


# ------------------------------------------------------------------ SMTP mock

class SMTPSession(threading.Thread):
    def __init__(self, conn):
        super().__init__(daemon=True)
        self.conn = conn
        self.f = conn.makefile("rb")

    def send(self, line):
        self.conn.sendall(line.encode() + b"\r\n")

    def run(self):
        self.send("220 pseudo-SMTP o2switch ESMTP")
        data_mode = False
        buf = b""
        while True:
            line = self.f.readline()
            if not line:
                return
            if data_mode:
                if line.strip() == b".":
                    with STATE.lock:
                        STATE.sent.append(buf)
                    self.send("250 2.0.0 Ok: message accepté")
                    data_mode = False
                    buf = b""
                else:
                    buf += line
                continue
            cmd = line.decode(errors="replace").strip().upper()
            if cmd.startswith("EHLO") or cmd.startswith("HELO"):
                self.send("250-pseudo-smtp")
                self.send("250 AUTH LOGIN")
            elif cmd.startswith("AUTH LOGIN"):
                self.send("334 " + base64.b64encode(b"Username:").decode())
                self.f.readline()
                self.send("334 " + base64.b64encode(b"Password:").decode())
                self.f.readline()
                self.send("235 2.7.0 Authentication successful")
            elif cmd.startswith("MAIL FROM") or cmd.startswith("RCPT TO"):
                self.send("250 2.1.0 Ok")
            elif cmd == "DATA":
                self.send("354 End data with <CR><LF>.<CR><LF>")
                data_mode = True
            elif cmd == "RSET":
                self.send("250 2.0.0 Ok")
            elif cmd == "NOOP":
                self.send("250 2.0.0 Ok")
            elif cmd == "QUIT":
                self.send("221 2.0.0 Bye")
                return
            else:
                self.send("250 2.0.0 Ok")


def run_smtp(port, cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(5)
    while True:
        conn, _ = srv.accept()
        SMTPSession(ctx.wrap_socket(conn, server_side=True)).start()


# ----------------------------------------------------------------- CalDAV mock

PROPFIND_HOME = """<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:">
 <D:response><D:href>/</D:href><D:propstat><D:prop>
  <D:current-user-principal><D:href>/principals/user/</D:href></D:current-user-principal>
 </D:prop></D:propstat></D:response>
</D:multistatus>"""

PROPFIND_PRINCIPAL = """<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
 <D:response><D:href>/principals/user/</D:href><D:propstat><D:prop>
  <C:calendar-home-set><D:href>/calendars/user/</D:href></C:calendar-home-set>
 </D:prop></D:propstat></D:response>
</D:multistatus>"""

PROPFIND_CALHOME = """<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
 <D:response><D:href>/calendars/user/calendar/</D:href><D:propstat><D:prop>
  <D:resourcetype><D:collection/><C:calendar/></D:resourcetype>
  <D:displayname>calendar</D:displayname>
 </D:prop></D:propstat></D:response>
</D:multistatus>"""


def _xml_escape_ics(ics: str) -> str:
    from xml.sax.saxutils import escape
    return escape(ics).replace("\r", "&#13;")


def _calendar_query_response():
    with STATE.lock:
        items = "".join(
            f'<D:response><D:href>{href}</D:href><D:propstat><D:prop>'
            f'<D:getetag>"{i}"</D:getetag><D:getcontenttype>text/calendar</D:getcontenttype>'
            f'<C:calendar-data>{_xml_escape_ics(ics)}</C:calendar-data>'
            f'</D:prop></D:propstat></D:response>'
            for i, (href, ics) in enumerate(STATE.events.items()))
    return ('<?xml version="1.0" encoding="utf-8"?>'
            f'<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">{items}</D:multistatus>')


class CalDAVHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _xml(self, body, code=207):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("DAV", "1, 2, 3, calendar-access")
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n else b""

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("DAV", "1, 2, 3, calendar-access")
        self.send_header("Allow", "OPTIONS, PROPFIND, PUT, REPORT, GET, DELETE")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        self._xml("<html>pseudo-CaldeAV</html>", 200)

    def do_PROPFIND(self):
        self._read_body()
        if self.path.startswith("/principals/"):
            self._xml(PROPFIND_PRINCIPAL)
        elif self.path.startswith("/calendars/"):
            self._xml(PROPFIND_CALHOME)
        else:
            self._xml(PROPFIND_HOME)

    def do_PUT(self):
        body = self._read_body()
        with STATE.lock:
            STATE.events[self.path] = body.decode(errors="replace")
        self.send_response(201)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_REPORT(self):
        self._read_body()
        self._xml(_calendar_query_response())

    def do_DELETE(self):
        with STATE.lock:
            STATE.events.pop(self.path, None)
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()


def run_caldav(port):
    srv = ThreadingHTTPServer(("127.0.0.1", port), CalDAVHandler)
    srv.serve_forever()


def start_mock(imap_port=1993, smtp_port=1465, caldav_port=12080):
    """Démarre le pseudo-serveur dans des threads. Retourne un handle d'arrêt."""
    crt, key = _self_signed_cert()
    threads = [
        threading.Thread(target=run_imap, args=(imap_port, crt, key), daemon=True),
        threading.Thread(target=run_smtp, args=(smtp_port, crt, key), daemon=True),
        threading.Thread(target=run_caldav, args=(caldav_port,), daemon=True),
    ]
    for t in threads:
        t.start()
    return {"imap_port": imap_port, "smtp_port": smtp_port, "caldav_port": caldav_port,
            "state": STATE}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--imap-port", type=int, default=993)
    parser.add_argument("--smtp-port", type=int, default=465)
    parser.add_argument("--caldav-port", type=int, default=2080)
    args = parser.parse_args()
    handle = start_mock(args.imap_port, args.smtp_port, args.caldav_port)
    print(f"Pseudo-serveur o2switch démarré : IMAP {handle['imap_port']} / "
          f"SMTP {handle['smtp_port']} / CalDAV http://127.0.0.1:{handle['caldav_port']}")
    threading.Event().wait()
