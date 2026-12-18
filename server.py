"""
Serveur MCP pour messageries o2switch (IMAP/SMTP) et agendas CalDAV,
multi-comptes, avec page d'administration web intégrée.

Routes :
  /mcp    -> serveur MCP (streamable HTTP, authentifié par Bearer MCP_TOKEN)
  /admin  -> page web de gestion (mot de passe ADMIN_PASSWORD)
  /api/*  -> API JSON utilisée par la page d'admin

Flux d'envoi (aucun e-mail ne part sans confirmation humaine) :
  1. L'IA prépare l'e-mail : prepare_send / prepare_reply -> aperçu + code CONF-XXXX
     (l'e-mail est aussi déposé dans le dossier Brouillons, visible dans son app mail)
  2. Le client relit l'aperçu et confirme explicitement
  3. confirm_send(code) envoie réellement, avec la signature (logo, coordonnées)
  4. cancel_send(code) annule ; list_pending suit les envois en attente

Dépendances (requirements.txt) :
    mcp
    caldav
    uvicorn
    beautifulsoup4
    pypdf
    python-docx
    openpyxl

Variables d'environnement :
    MCP_TOKEN=<jeton long aléatoire>        # fourni à Mistral (connecteur)
    ADMIN_PASSWORD=<mot de passe admin>     # pour la page /admin
    DATA_DIR=/data                          # volume persistant (SQLite)
    MCP_PORT=8080
    MISTRAL_API_KEY=<facultatif>            # OCR Mistral pour PDF scannés / images
"""

import os
import re
import json
import time
import string
import secrets
import sqlite3
import imaplib
import smtplib
import email
from email.header import decode_header, make_header
from email.utils import parseaddr, formatdate, make_msgid
from email import policy
from email.message import EmailMessage
from datetime import datetime, timedelta, timezone
from typing import Optional

from bs4 import BeautifulSoup
from caldav import DAVClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, HTMLResponse
from starlette.routing import Route, Mount
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

# ------------------------------------------------------------------ configuration

MCP_TOKEN = os.environ["MCP_TOKEN"]
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "mcp.db")

mcp = FastMCP(
    "mail-agenda-o2switch",
    host="0.0.0.0",
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", "mcp.vp2m.cloud", "mcp.vp2m.cloud:*"],
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*",
                         "https://mcp.vp2m.cloud", "https://mcp.vp2m.cloud:*"],
    ),
)

# ------------------------------------------------------------------ base de données

def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    with db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT UNIQUE NOT NULL,
                mail_host TEXT NOT NULL,
                mail_user TEXT NOT NULL,
                mail_password TEXT NOT NULL,
                caldav_url TEXT DEFAULT '',
                caldav_user TEXT DEFAULT '',
                caldav_password TEXT DEFAULT '',
                caldav_calendar TEXT DEFAULT 'calendar',
                tz_offset TEXT DEFAULT '+01:00',
                signature_html TEXT DEFAULT '',
                logo_base64 TEXT DEFAULT '',
                logo_mime TEXT DEFAULT '',
                enabled INTEGER DEFAULT 1
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_sends (
                code TEXT PRIMARY KEY,
                account_id INTEGER NOT NULL,
                kind TEXT NOT NULL,             -- 'send' ou 'reply'
                to_addr TEXT NOT NULL,
                cc TEXT DEFAULT '',
                bcc TEXT DEFAULT '',
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                in_reply_to TEXT DEFAULT '',
                references_ TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT UNIQUE NOT NULL,
                token TEXT UNIQUE NOT NULL,
                is_admin INTEGER DEFAULT 0,
                enabled INTEGER DEFAULT 1
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS account_shares (
                account_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                PRIMARY KEY (account_id, user_id)
            )
        """)
        # user super-admin seedé depuis MCP_TOKEN (bootstrap)
        conn.execute(
            "INSERT OR IGNORE INTO users (label, token, is_admin, enabled) VALUES ('admin', ?, 1, 1)",
            (MCP_TOKEN,))
        # migration douce si la base existe déjà
        for col, ddl in (
            ("signature_html", "ALTER TABLE accounts ADD COLUMN signature_html TEXT DEFAULT ''"),
            ("logo_base64", "ALTER TABLE accounts ADD COLUMN logo_base64 TEXT DEFAULT ''"),
            ("logo_mime", "ALTER TABLE accounts ADD COLUMN logo_mime TEXT DEFAULT ''"),
        ):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError:
                pass  # colonne déjà présente

import contextvars

_current_user = contextvars.ContextVar("mcp_current_user", default=None)

def user_for_token(token: str) -> Optional[sqlite3.Row]:
    """Résout un Bearer token vers un user actif (None si inconnu)."""
    with db() as conn:
        return conn.execute("SELECT * FROM users WHERE token = ? AND enabled = 1", (token,)).fetchone()

def current_user() -> sqlite3.Row:
    """User de la requête courante (middleware), ou super-admin hors requête HTTP."""
    user = _current_user.get()
    if user is not None:
        return user
    with db() as conn:
        return conn.execute(
            "SELECT * FROM users WHERE is_admin = 1 AND enabled = 1 ORDER BY id LIMIT 1").fetchone()

def get_account(label: Optional[str] = None, user: Optional[sqlite3.Row] = None) -> sqlite3.Row:
    """Compte actif, restreint aux comptes partagés avec l'user (sauf super-admin)."""
    user = user or current_user()
    with db() as conn:
        if user is not None and not user["is_admin"]:
            base = ("SELECT a.* FROM accounts a JOIN account_shares s ON s.account_id = a.id "
                    "WHERE s.user_id = ? AND a.enabled = 1")
            params = [user["id"]]
            if label:
                row = conn.execute(base + " AND a.label = ?", params + [label]).fetchone()
            else:
                row = conn.execute(base + " ORDER BY a.id LIMIT 1", params).fetchone()
        elif label:
            row = conn.execute("SELECT * FROM accounts WHERE label = ? AND enabled = 1", (label,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM accounts WHERE enabled = 1 ORDER BY id LIMIT 1").fetchone()
        if not row:
            raise RuntimeError(
                "Aucun compte configuré ou partagé avec vous." if not label else
                f"Compte « {label} » introuvable ou non partagé avec vous. "
                "Ajoutez-le depuis la page d'administration /admin."
            )
        return row

def local_tz(offset: str) -> timezone:
    m = re.match(r"([+-])(\d{2}):?(\d{2})", offset or "+01:00")
    if not m:
        return timezone.utc
    sign = 1 if m.group(1) == "+" else -1
    return timezone(sign * timedelta(hours=int(m.group(2)), minutes=int(m.group(3))))

# ------------------------------------------------------------------- utilitaires mail

def _decode_hdr(value) -> str:
    if value is None:
        return ""
    try:
        return str(make_header(decode_header(str(value))))
    except Exception:
        return str(value)

def _body_to_text(msg) -> str:
    html, plain = None, None
    for part in msg.walk():
        ctype = part.get_content_type()
        disp = part.get_content_disposition()
        if ctype == "text/plain" and plain is None and disp != "attachment":
            plain = part.get_content()
        elif ctype == "text/html" and html is None and disp != "attachment":
            html = part.get_content()
    if plain:
        return plain
    if html:
        return BeautifulSoup(html, "html.parser").get_text(separator="\n", strip=True)
    return ""

def _imap(acc: sqlite3.Row) -> imaplib.IMAP4_SSL:
    client = imaplib.IMAP4_SSL(acc["mail_host"], 993)
    client.login(acc["mail_user"], acc["mail_password"])
    return client

def _smtp(acc: sqlite3.Row) -> smtplib.SMTP_SSL:
    client = smtplib.SMTP_SSL(acc["mail_host"], 465)
    client.login(acc["mail_user"], acc["mail_password"])
    return client

def _imap_utf7(name: str) -> str:
    """Encode un nom de dossier IMAP en UTF-7 modifié (RFC 3501) — imaplib n'accepte que l'ASCII."""
    import base64
    if name.isascii():
        return name.replace("&", "&-")
    b64 = base64.b64encode(name.encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
    return "&" + b64 + "-"

def _find_folder(imap: imaplib.IMAP4_SSL, patterns: tuple) -> str:
    """Retrouve un dossier système (Brouillons, Sent...) quel que soit son nom exact."""
    typ, data = imap.list()
    candidates = []
    for line in data or []:
        m = re.search(rb' "?([^" /]+)"?$', line or b"")
        if m:
            candidates.append(m.group(1).decode())
    for pat in patterns:
        for name in candidates:
            if pat in name.lower():
                return name
    return ""

def _summary(msg, uid: int) -> dict:
    return {
        "uid": uid,
        "from": _decode_hdr(msg.get("From")),
        "subject": _decode_hdr(msg.get("Subject")),
        "date": msg.get("Date", ""),
        "snippet": _body_to_text(msg)[:400].strip(),
    }

def _parse_date(value: str, tz: timezone) -> datetime:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=tz)
        except ValueError:
            continue
    raise ValueError(f"Date invalide : {value} (formats attendus YYYY-MM-DD ou YYYY-MM-DD HH:MM)")

# ----------------------------------------------------------------------- signature

def _signature_parts(acc: sqlite3.Row) -> tuple[str, str]:
    """Retourne (signature texte brut, signature HTML) du compte.
    Le logo intégré est inséré en pièce jointe CID pour un affichage fiable
    dans tous les clients (Gmail, Outlook, Apple Mail...)."""
    sig_html = acc["signature_html"] or ""
    if not sig_html.strip():
        return "", ""
    if acc["logo_base64"] and "cid:mcp-logo" not in sig_html and "<img" not in sig_html.lower():
        # pas d'image déclarée dans la signature : on ajoute le logo au-dessus
        sig_html = f'<div style="margin-bottom:8px"><img src="cid:mcp-logo" alt="logo" style="max-height:80px"></div>' + sig_html
    sig_text = BeautifulSoup(sig_html, "html.parser").get_text(separator="\n", strip=True)
    return sig_text, sig_html

def _compose(acc: sqlite3.Row, body: str, subject: str, to: str, cc: str = "",
             bcc: str = "", in_reply_to: str = "", references: str = "") -> EmailMessage:
    """Construit l'e-mail final : corps en texte + HTML, avec signature et logo."""
    sig_text, sig_html = _signature_parts(acc)
    plain = body if not sig_text else f"{body}\n\n-- \n{sig_text}"
    body_html = body.replace("\n", "<br>")
    if sig_html:
        html = f'<div style="font-family:Arial,sans-serif;font-size:14px;color:#1b2330">{body_html}<br><br>{sig_html}</div>'
    else:
        html = f'<div style="font-family:Arial,sans-serif;font-size:14px;color:#1b2330">{body_html}</div>'
    msg = EmailMessage()
    msg["From"] = acc["mail_user"]
    msg["To"] = to
    if cc: msg["Cc"] = cc
    if bcc: msg["Bcc"] = bcc
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=acc["mail_user"].split("@")[-1])
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    msg.set_content(plain)
    msg.add_alternative(html, subtype="html")
    if acc["logo_base64"]:
        import base64
        img_data = base64.b64decode(acc["logo_base64"])
        mime = (acc["logo_mime"] or "image/png").split("/")
        # image en pièce jointe "related" référencée par cid -> affichée dans
        # tous les clients (Gmail, Outlook, Apple Mail) sans héberger le logo
        msg.get_payload()[1].add_related(
            img_data, maintype=mime[0] or "image",
            subtype=mime[1] if len(mime) > 1 else "png", cid="mcp-logo",
        )
    return msg

# ---------------------------------------------------------- code de confirmation

def _new_code() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "CONF-" + "".join(secrets.choice(alphabet) for _ in range(5))

def _store_pending(acc: sqlite3.Row, kind: str, to: str, subject: str, body: str,
                   cc: str = "", bcc: str = "", in_reply_to: str = "", references: str = "") -> str:
    code = _new_code()
    now = datetime.now(local_tz(acc["tz_offset"]))
    with db() as conn:
        conn.execute(
            "INSERT INTO pending_sends VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (code, acc["id"], kind, to, cc, bcc, subject, body, in_reply_to, references,
             now.isoformat(), (now + timedelta(hours=48)).isoformat()),
        )
    return code

def _preview(acc: sqlite3.Row, code: str, to: str, subject: str, body: str, cc: str) -> str:
    sig_text, _ = _signature_parts(acc)
    return json.dumps({
        "statut": "PRET A ENVOYER - EN ATTENTE DE CONFIRMATION",
        "code": code,
        "compte": acc["label"],
        "de": acc["mail_user"],
        "a": to, "cc": cc, "objet": subject,
        "corps": body,
        "signature_ajoutee": bool(sig_text),
        "expire_dans": "48 heures",
        "instructions": (
            "Montre cet aperçu au client et demande sa confirmation EXPLICITE. "
            f"Seulement s'il confirme, appelle confirm_send avec le code {code}. "
            f"En cas de refus ou d'hésitation, appelle cancel_send avec le code {code}. "
            "N'appelle JAMAIS confirm_send sans accord clair du client."
        ),
    }, ensure_ascii=False, indent=1)

def _save_draft_copy(acc: sqlite3.Row, msg: EmailMessage):
    """Dépose aussi le brouillon dans le dossier Brouillons IMAP (visible dans l'app mail)."""
    try:
        imap = _imap(acc)
        try:
            folder = _find_folder(imap, ("draft", "brouillon")) or "Drafts"
            imap.append(_imap_utf7(folder), "", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        finally:
            imap.logout()
    except Exception:
        pass  # le brouillon IMAP est un confort, pas une obligation

def _save_sent_copy(acc: sqlite3.Row, msg: EmailMessage):
    """Archive l'e-mail envoyé dans le dossier Sent."""
    try:
        imap = _imap(acc)
        try:
            folder = _find_folder(imap, ("sent", "envoy")) or "Sent"
            imap.append(_imap_utf7(folder), r"\Seen", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        finally:
            imap.logout()
    except Exception:
        pass

# ------------------------------------------------------------------ outils MCP : lecture

@mcp.tool()
def list_emails(account: str = "", folder: str = "INBOX", filter: str = "unread", limit: int = 15) -> str:
    """Liste les e-mails d'un compte. filter : 'unread', 'all', 'today' ou 'from:adresse'."""
    acc = get_account(account or None, current_user())
    tz = local_tz(acc["tz_offset"])
    criteria = {
        "unread": "UNSEEN",
        "all": "ALL",
        "today": f'(SINCE "{datetime.now(tz).strftime("%d-%b-%Y")}")',
    }.get(filter)
    if criteria is None:
        if filter.startswith("from:"):
            criteria = f'(FROM "{filter[5:]}")'
        else:
            raise ValueError("filter doit valoir unread, all, today ou from:adresse")
    imap = _imap(acc)
    try:
        imap.select(_imap_utf7(folder), readonly=True)
        typ, data = imap.uid("search", None, criteria)
        uids = (data[0].split() if data and data[0] else [])[-limit:]
        results = []
        for uid in reversed(uids):
            uid = uid.decode() if isinstance(uid, bytes) else str(uid)  # data[0].split() -> bytes
            typ, fdata = imap.uid("fetch", uid, "(RFC822)")
            if typ == "OK" and fdata and fdata[0]:
                msg = email.message_from_bytes(fdata[0][1], policy=policy.default)
                results.append(_summary(msg, int(uid)))
        return json.dumps(results, ensure_ascii=False, indent=1)
    finally:
        imap.logout()

@mcp.tool()
def search_emails(query: str, account: str = "", folder: str = "INBOX", limit: int = 20) -> str:
    """Recherche plein texte (objet, expéditeur, corps) dans les 200 derniers e-mails."""
    acc = get_account(account or None, current_user())
    imap = _imap(acc)
    try:
        imap.select(_imap_utf7(folder), readonly=True)
        typ, data = imap.uid("search", None, "ALL")
        uids = (data[0].split() if data and data[0] else [])[-200:]
        q = query.lower()
        results = []
        for uid in reversed(uids):
            uid = uid.decode() if isinstance(uid, bytes) else str(uid)  # data[0].split() -> bytes
            typ, fdata = imap.uid("fetch", uid, "(RFC822)")
            if typ != "OK" or not fdata or not fdata[0]:
                continue
            msg = email.message_from_bytes(fdata[0][1], policy=policy.default)
            if q in (_decode_hdr(msg.get("Subject")) + _decode_hdr(msg.get("From")) + _body_to_text(msg)).lower():
                results.append(_summary(msg, int(uid)))
                if len(results) >= limit:
                    break
        return json.dumps(results, ensure_ascii=False, indent=1)
    finally:
        imap.logout()

@mcp.tool()
def read_email(uid: int, account: str = "", folder: str = "INBOX", mark_seen: bool = True) -> str:
    """Retourne le contenu complet d'un e-mail par son UID, avec la liste de ses pièces jointes."""
    acc = get_account(account or None, current_user())
    imap = _imap(acc)
    try:
        imap.select(_imap_utf7(folder), readonly=not mark_seen)
        if mark_seen:
            imap.uid("store", str(uid), "+FLAGS", "(\\Seen)")
        typ, data = imap.uid("fetch", str(uid), "(RFC822)")
        if typ != "OK" or not data or not data[0]:
            return "E-mail introuvable."
        msg = email.message_from_bytes(data[0][1], policy=policy.default)
        attachments = [p.get_filename() for p in msg.walk()
                       if p.get_content_disposition() == "attachment" and p.get_filename()]
        return json.dumps({
            **{k: _decode_hdr(msg.get(k)) for k in ("From", "To", "Cc", "Subject", "Date")},
            "message_id": msg.get("Message-ID", ""),
            "body": _body_to_text(msg),
            "attachments": attachments,
        }, ensure_ascii=False, indent=1)
    finally:
        imap.logout()

@mcp.tool()
def read_attachment(uid: int, attachment: str, account: str = "", folder: str = "INBOX", max_chars: int = 15000) -> str:
    """Extrait et lit le contenu d'une pièce jointe d'un e-mail.
    attachment : nom du fichier (ex. "devis.pdf") ou position ("1", "2"...).
    Formats lus : PDF, DOCX, XLSX, CSV, texte, images (OCR Mistral si MISTRAL_API_KEY)."""
    acc = get_account(account or None, current_user())
    imap = _imap(acc)
    try:
        imap.select(_imap_utf7(folder), readonly=True)
        typ, data = imap.uid("fetch", str(uid), "(RFC822)")
        if typ != "OK" or not data or not data[0]:
            return "E-mail introuvable."
        msg = email.message_from_bytes(data[0][1], policy=policy.default)
    finally:
        imap.logout()

    parts = [p for p in msg.walk() if p.get_content_disposition() == "attachment" and p.get_filename()]
    if not parts:
        return "Cet e-mail n'a pas de pièce jointe."
    if attachment.isdigit():
        idx = int(attachment) - 1
        if not 0 <= idx < len(parts):
            return f"Pièce n°{attachment} introuvable (1 à {len(parts)})."
        part = parts[idx]
    else:
        part = next((p for p in parts if p.get_filename() == attachment), None)
        if part is None:
            return "Pièce jointe introuvable. Noms : " + ", ".join(p.get_filename() for p in parts)

    filename = part.get_filename()
    payload = part.get_payload(decode=True) or b""
    mimetype = part.get_content_type()
    lower = (filename or "").lower()

    try:
        if mimetype == "application/pdf" or lower.endswith(".pdf"):
            from pypdf import PdfReader
            import io
            text = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(payload)).pages).strip()
            if not text and os.environ.get("MISTRAL_API_KEY"):
                return _ocr_mistral(payload, filename, max_chars)
            if not text:
                return "PDF sans couche texte (probablement scanné). Définissez MISTRAL_API_KEY pour activer l'OCR."
            return _truncate(text, filename, max_chars)
        if lower.endswith(".docx") or "wordprocessingml" in mimetype:
            import io
            from docx import Document
            doc = Document(io.BytesIO(payload))
            text = "\n".join(p.text for p in doc.paragraphs)
            for table in doc.tables:
                text += "\n" + "\n".join(" | ".join(c.text for c in row.cells) for row in table.rows)
            return _truncate(text, filename, max_chars)
        if lower.endswith(".xlsx") or "spreadsheetml" in mimetype:
            import io
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(payload), read_only=True, data_only=True)
            out = []
            for sheet in wb.worksheets:
                out.append(f"### Feuille : {sheet.title}")
                for row in sheet.iter_rows(values_only=True):
                    if any(v is not None for v in row):
                        out.append(" | ".join("" if v is None else str(v) for v in row))
            return _truncate("\n".join(out), filename, max_chars)
        if lower.endswith((".csv", ".txt", ".json", ".xml", ".html", ".htm")) or mimetype.startswith("text/"):
            for enc in ("utf-8", "latin-1"):
                try:
                    return _truncate(payload.decode(enc), filename, max_chars)
                except UnicodeDecodeError:
                    continue
        if mimetype.startswith("image/"):
            if os.environ.get("MISTRAL_API_KEY"):
                return _ocr_mistral(payload, filename, max_chars)
            return "Image jointe : définissez MISTRAL_API_KEY pour activer l'OCR."
        return (f"Format non supporté pour la lecture : {filename} ({mimetype}). "
                "Formats lus : PDF, DOCX, XLSX, CSV, texte, images (OCR).")
    except Exception as e:
        return f"Erreur à la lecture de {filename} : {e}"

def _truncate(text: str, filename: str, max_chars: int) -> str:
    text = text.strip()
    if len(text) > max_chars:
        return f"[{filename} - extrait, {len(text)} caractères au total]\n" + text[:max_chars] + "\n[...tronqué]"
    return f"[{filename}]\n{text}"

def _ocr_mistral(payload: bytes, filename: str, max_chars: int) -> str:
    """OCR des PDF scannés et images via l'API Mistral (https://api.mistral.ai/v1/ocr)."""
    import base64, urllib.request
    key = os.environ["MISTRAL_API_KEY"]
    if filename.lower().endswith(".pdf"):
        body = json.dumps({
            "model": "mistral-ocr",
            "document": {"type": "document_url", "document_url": "data:application/pdf;base64," + base64.b64encode(payload).decode()},
        }).encode()
    else:
        body = json.dumps({
            "model": "mistral-ocr",
            "image": {"type": "image_url", "image_url": "data:image/png;base64," + base64.b64encode(payload).decode()},
        }).encode()
    req = urllib.request.Request(
        "https://api.mistral.ai/v1/ocr", data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        result = json.loads(resp.read())
    text = "\n".join(page.get("markdown", "") for page in result.get("pages", []))
    return _truncate(text, filename + " (OCR)", max_chars)

@mcp.tool()
def mark_email(uid: int, seen: bool = True, account: str = "", folder: str = "INBOX") -> str:
    """Marque un e-mail lu/non lu."""
    acc = get_account(account or None, current_user())
    imap = _imap(acc)
    try:
        imap.select(_imap_utf7(folder))
        imap.uid("store", str(uid), "+FLAGS" if seen else "-FLAGS", "(\\Seen)")
        return "OK"
    finally:
        imap.logout()

# ------------------------------------------------- outils MCP : envoi avec validation

@mcp.tool()
def prepare_send(to: str, subject: str, body: str, account: str = "", cc: str = "", bcc: str = "") -> str:
    """PREPARE un e-mail sans l'envoyer. Retourne un aperçu avec un code de confirmation.
    L'e-mail ne partira QUE si le client confirme, via confirm_send(code).
    Toujours : montrer l'aperçu au client, obtenir sa confirmation explicite, puis confirmer.
    Une copie est déposée dans ses Brouillons."""
    acc = get_account(account or None, current_user())
    code = _store_pending(acc, "send", to, subject, body, cc, bcc)
    _save_draft_copy(acc, _compose(acc, body, subject, to, cc, bcc))
    return _preview(acc, code, to, subject, body, cc)

@mcp.tool()
def prepare_reply(uid: int, body: str, account: str = "", folder: str = "INBOX", reply_all: bool = False) -> str:
    """PREPARE une réponse à un e-mail (UID) sans l'envoyer. Retourne un aperçu avec un code.
    L'e-mail ne partira QUE si le client confirme via confirm_send(code).
    Toujours : montrer l'aperçu, obtenir sa confirmation explicite, puis confirmer."""
    acc = get_account(account or None, current_user())
    imap = _imap(acc)
    try:
        imap.select(_imap_utf7(folder), readonly=True)
        typ, data = imap.uid("fetch", str(uid), "(RFC822)")
        if typ != "OK" or not data or not data[0]:
            return "E-mail original introuvable."
        original = email.message_from_bytes(data[0][1], policy=policy.default)
    finally:
        imap.logout()
    to_addr = _decode_hdr(original.get("Reply-To") or original.get("From"))
    subject = "Re: " + _decode_hdr(original.get("Subject"))
    cc = ""
    if reply_all:
        others = [a for a in (_decode_hdr(original.get("To")) + "," + _decode_hdr(original.get("Cc"))).split(",") if a.strip()]
        cc = ", ".join(dict.fromkeys(a.strip() for a in others if parseaddr(a)[1].lower() != acc["mail_user"].lower()))
    full_body = body + f"\n\n----- Message d'origine -----\nDe : {to_addr}\nObjet : {subject}\n\n{_body_to_text(original)}"
    code = _store_pending(acc, "reply", to_addr, subject, full_body, cc,
                          in_reply_to=original.get("Message-ID", "") or "",
                          references=original.get("Message-ID", "") or "")
    _save_draft_copy(acc, _compose(acc, full_body, subject, to_addr, cc,
                                    in_reply_to=original.get("Message-ID", "") or "",
                                    references=original.get("Message-ID", "") or ""))
    return _preview(acc, code, to_addr, subject, full_body, cc)

@mcp.tool()
def confirm_send(code: str, account: str = "") -> str:
    """ENVOIE un e-mail préparé. N'appeler QUE si le client a explicitement confirmé
    l'aperçu correspondant à ce code (CONF-XXXXX). Sinon, utiliser cancel_send."""
    acc = get_account(account or None, current_user())
    with db() as conn:
        row = conn.execute("SELECT * FROM pending_sends WHERE code = ?", (code,)).fetchone()
        if not row:
            return f"Aucun envoi en attente avec le code {code}. Liste : list_pending."
        if row["account_id"] != acc["id"]:
            return "Code rattaché à un autre compte."
        if row["expires_at"] < datetime.now().isoformat():
            conn.execute("DELETE FROM pending_sends WHERE code = ?", (code,))
            return "Ce code a expiré (48 h). Reprenez avec prepare_send."
    msg = _compose(acc, row["body"], row["subject"], row["to_addr"], row["cc"], row["bcc"],
                   row["in_reply_to"], row["references_"])
    with _smtp(acc) as smtp:
        smtp.send_message(msg)
    _save_sent_copy(acc, msg)
    with db() as conn:
        conn.execute("DELETE FROM pending_sends WHERE code = ?", (code,))
    return f"E-mail envoyé à {row['to_addr']} depuis {acc['label']} ({acc['mail_user']}). Objet : {row['subject']}"

@mcp.tool()
def cancel_send(code: str) -> str:
    """Annule un envoi préparé (refus ou hésitation du client)."""
    with db() as conn:
        cur = conn.execute("DELETE FROM pending_sends WHERE code = ?", (code,))
    return f"Envoi {code} annulé." if cur.rowcount else f"Aucun envoi en attente avec le code {code}."

@mcp.tool()
def list_pending(account: str = "") -> str:
    """Liste les e-mails préparés en attente de confirmation, avec leur code."""
    user = current_user()
    with db() as conn:
        base = ("SELECT p.code, a.label, p.to_addr, p.subject, p.created_at, p.expires_at "
                "FROM pending_sends p JOIN accounts a ON a.id = p.account_id")
        if user is not None and not user["is_admin"]:
            base += " JOIN account_shares s ON s.account_id = a.id AND s.user_id = ?"
            params = [user["id"]]
            if account:
                rows = conn.execute(base + " WHERE a.label = ?", params + [account]).fetchall()
            else:
                rows = conn.execute(base, params).fetchall()
        elif account:
            rows = conn.execute(base + " WHERE a.label = ?", (account,)).fetchall()
        else:
            rows = conn.execute(base).fetchall()
    return json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=1)

# ------------------------------------------------------------------ outils MCP : agenda

def _calendar(acc: sqlite3.Row):
    if not acc["caldav_url"]:
        raise RuntimeError(f"Pas de calendrier CalDAV configuré pour « {acc['label']} ».")
    client = DAVClient(url=acc["caldav_url"], username=acc["caldav_user"], password=acc["caldav_password"])
    principal = client.principal()
    for cal in principal.calendars():
        if acc["caldav_calendar"].lower() in str(cal.url).lower():
            return cal
    calendars = principal.calendars()
    if not calendars:
        raise RuntimeError("Aucun calendrier CalDAV trouvé (vérifiez l'URL :2080 et les identifiants).")
    return calendars[0]

@mcp.tool()
def list_events(start: str, end: str, account: str = "") -> str:
    """Liste les événements de l'agenda entre deux dates (YYYY-MM-DD ou YYYY-MM-DD HH:MM)."""
    acc = get_account(account or None, current_user())
    tz = local_tz(acc["tz_offset"])
    events = _calendar(acc).search(start=_parse_date(start, tz), end=_parse_date(end, tz), event=True, expand=True)
    results = []
    for ev in events:
        for comp in ev.icalendar_instance.walk("VEVENT"):
            results.append({
                "uid": str(comp.get("UID", "")),
                "summary": str(comp.get("SUMMARY", "")),
                "start": str(comp.get("DTSTART").dt if comp.get("DTSTART") else ""),
                "end": str(comp.get("DTEND").dt if comp.get("DTEND") else ""),
                "location": str(comp.get("LOCATION", "")),
                "description": str(comp.get("DESCRIPTION", "")),
                "attendees": [str(a) for a in comp.get("ATTENDEE", [])],
            })
    results.sort(key=lambda e: e["start"])
    return json.dumps(results, ensure_ascii=False, indent=1)

@mcp.tool()
def create_event(summary: str, start: str, end: str, account: str = "",
                 description: str = "", location: str = "", attendees: str = "") -> str:
    """Crée un événement dans l'agenda partagé (synchronisé iPhone).
    attendees : e-mails séparés par des virgules."""
    acc = get_account(account or None, current_user())
    tz = local_tz(acc["tz_offset"])
    cal = _calendar(acc)
    ev = cal.save_event(
        dtstart=_parse_date(start, tz), dtend=_parse_date(end, tz),
        summary=summary, description=description, location=location,
    )
    addrs = [a.strip() for a in attendees.split(",") if a.strip()]
    if addrs:
        comp = ev.icalendar_instance.walk("VEVENT")[0]
        for a in addrs:
            comp.add("ATTENDEE", f"mailto:{a}")
        ev.save()
    return f"Événement « {summary} » créé le {start}."

@mcp.tool()
def delete_event(uid: str, account: str = "") -> str:
    """Supprime un événement par son UID."""
    _calendar(get_account(account or None, current_user())).event_by_uid(uid).delete()
    return f"Événement {uid} supprimé."

@mcp.tool()
def find_free_slots(day: str, account: str = "", from_hour: int = 8, to_hour: int = 19, slot_minutes: int = 60) -> str:
    """Trouve les créneaux libres d'une journée (YYYY-MM-DD)."""
    acc = get_account(account or None, current_user())
    tz = local_tz(acc["tz_offset"])
    day_dt = _parse_date(day, tz)
    busy = []
    for ev in _calendar(acc).search(start=day_dt.replace(hour=0), end=day_dt.replace(hour=23, minute=59), event=True):
        for comp in ev.icalendar_instance.walk("VEVENT"):
            if comp.get("DTSTART") and comp.get("DTEND"):
                busy.append((comp["DTSTART"].dt, comp["DTEND"].dt))
    free, cursor = [], day_dt.replace(hour=from_hour)
    while cursor + timedelta(minutes=slot_minutes) <= day_dt.replace(hour=to_hour):
        slot_end = cursor + timedelta(minutes=slot_minutes)
        if not any(cursor < b and slot_end > a for a, b in busy):
            free.append(cursor.strftime("%H:%M"))
        cursor += timedelta(minutes=slot_minutes)
    return json.dumps({"day": day, "busy": [[str(a), str(b)] for a, b in busy], "free_slots": free})

@mcp.tool()
def list_accounts() -> str:
    """Liste les comptes partagés avec vous (paramètre account des autres outils)."""
    user = current_user()
    with db() as conn:
        if user is not None and not user["is_admin"]:
            rows = conn.execute(
                "SELECT a.label, a.mail_user, a.enabled FROM accounts a "
                "JOIN account_shares s ON s.account_id = a.id "
                "WHERE s.user_id = ? ORDER BY a.id", (user["id"],)).fetchall()
        else:
            rows = conn.execute("SELECT label, mail_user, enabled FROM accounts ORDER BY id").fetchall()
    return json.dumps([dict(r) for r in rows], ensure_ascii=False)

# -------------------------------------------------------------- API d'administration

async def _check_admin(request: Request) -> bool:
    return request.headers.get("X-Admin-Password") == ADMIN_PASSWORD

async def accounts_api(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    with db() as conn:
        rows = conn.execute(
            "SELECT id, label, mail_host, mail_user, caldav_url, caldav_user, caldav_calendar, "
            "tz_offset, enabled, signature_html, (logo_base64 != '') AS has_logo FROM accounts ORDER BY id"
        ).fetchall()
    return JSONResponse([dict(r) for r in rows])

async def account_create(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    data = await request.json()
    required = ["label", "mail_host", "mail_user", "mail_password"]
    if not all(data.get(f) for f in required):
        return JSONResponse({"error": f"Champs requis : {', '.join(required)}"}, status_code=400)
    try:
        with db() as conn:
            conn.execute(
                "INSERT INTO accounts (label, mail_host, mail_user, mail_password, caldav_url, caldav_user, "
                "caldav_password, caldav_calendar, tz_offset) VALUES (?,?,?,?,?,?,?,?,?)",
                (data["label"], data["mail_host"], data["mail_user"], data["mail_password"],
                 data.get("caldav_url", ""), data.get("caldav_user", data["mail_user"]),
                 data.get("caldav_password", data["mail_password"]),
                 data.get("caldav_calendar", "calendar"), data.get("tz_offset", "+01:00")),
            )
    except sqlite3.IntegrityError:
        return JSONResponse({"error": "Cette étiquette existe déjà"}, status_code=409)
    return JSONResponse({"ok": True}, status_code=201)

async def account_update(request: Request):
    """Met à jour signature HTML, logo (base64) ou état d'un compte."""
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    data = await request.json()
    sets, params = [], []
    for field in ("signature_html", "logo_base64", "logo_mime", "enabled", "tz_offset", "caldav_calendar"):
        if field in data:
            sets.append(f"{field} = ?")
            params.append(data[field])
    if not sets:
        return JSONResponse({"error": "rien à mettre à jour"}, status_code=400)
    params.append(int(request.path_params["id"]))
    with db() as conn:
        conn.execute(f"UPDATE accounts SET {', '.join(sets)} WHERE id = ?", params)
    return JSONResponse({"ok": True})

async def account_delete(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    with db() as conn:
        conn.execute("DELETE FROM accounts WHERE id = ?", (int(request.path_params["id"]),))
    return JSONResponse({"ok": True})

async def account_test(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    with db() as conn:
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (int(request.path_params["id"]),)).fetchone()
    if not row:
        return JSONResponse({"error": "introuvable"}, status_code=404)
    result = {"imap": "non testé", "smtp": "non testé", "caldav": "non testé"}
    try:
        with _imap(row) as c:
            c.select("INBOX", readonly=True)
        result["imap"] = "OK"
    except Exception as e:
        result["imap"] = f"ERREUR : {e}"
    try:
        with _smtp(row):
            pass
        result["smtp"] = "OK"
    except Exception as e:
        result["smtp"] = f"ERREUR : {e}"
    if row["caldav_url"]:
        try:
            cals = _calendar(row)
            result["caldav"] = f"OK ({str(cals.url).rstrip('/').split('/')[-1] or 'calendrier'})"
        except Exception as e:
            result["caldav"] = f"ERREUR : {e}"
    return JSONResponse(result)

async def pending_api(request: Request):
    """Envois préparés en attente de confirmation (visibles et annulables depuis la page)."""
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    with db() as conn:
        rows = conn.execute(
            "SELECT p.code, a.label, p.to_addr, p.cc, p.subject, p.body, p.created_at, p.expires_at "
            "FROM pending_sends p JOIN accounts a ON a.id = p.account_id ORDER BY p.created_at DESC"
        ).fetchall()
    return JSONResponse([dict(r) for r in rows])

async def pending_cancel(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    code = request.path_params["code"]
    with db() as conn:
        cur = conn.execute("DELETE FROM pending_sends WHERE code = ?", (code,))
    return JSONResponse({"ok": bool(cur.rowcount)})

async def users_api(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    with db() as conn:
        rows = conn.execute("SELECT id, label, is_admin, enabled FROM users ORDER BY id").fetchall()
    return JSONResponse([dict(r) for r in rows])

async def user_create(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    data = await request.json()
    label = str(data.get("label", "")).strip()
    if not label:
        return JSONResponse({"error": "label requis"}, status_code=400)
    token = secrets.token_hex(24)
    try:
        with db() as conn:
            conn.execute("INSERT INTO users (label, token, is_admin, enabled) VALUES (?, ?, 0, 1)",
                         (label, token))
    except sqlite3.IntegrityError:
        return JSONResponse({"error": "Ce label existe déjà"}, status_code=409)
    # le token n'est renvoyé qu'une fois, à l'admin, pour configurer le connecteur Le Chat
    return JSONResponse({"ok": True, "label": label, "token": token}, status_code=201)

async def user_update(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    data = await request.json()
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(request.path_params["id"]),)).fetchone()
        if not row or row["is_admin"]:
            return JSONResponse({"error": "modification du super-admin interdite"}, status_code=400)
        if "enabled" in data:
            conn.execute("UPDATE users SET enabled = ? WHERE id = ?", (int(data["enabled"]), row["id"]))
    return JSONResponse({"ok": True})

async def user_regenerate(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    token = secrets.token_hex(24)
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(request.path_params["id"]),)).fetchone()
        if not row or row["is_admin"]:
            return JSONResponse({"error": "régénération du super-admin interdite"}, status_code=400)
        conn.execute("UPDATE users SET token = ? WHERE id = ?", (token, row["id"]))
    return JSONResponse({"ok": True, "token": token})

async def user_delete(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    with db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (int(request.path_params["id"]),)).fetchone()
        if not row or row["is_admin"]:
            return JSONResponse({"error": "suppression du super-admin interdite"}, status_code=400)
        conn.execute("DELETE FROM account_shares WHERE user_id = ?", (row["id"],))
        conn.execute("DELETE FROM users WHERE id = ?", (row["id"],))
    return JSONResponse({"ok": True})

async def shares_get(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    with db() as conn:
        rows = conn.execute(
            "SELECT u.id, u.label FROM account_shares s JOIN users u ON u.id = s.user_id "
            "WHERE s.account_id = ?", (int(request.path_params["id"]),)).fetchall()
    return JSONResponse([dict(r) for r in rows])

async def shares_put(request: Request):
    if not await _check_admin(request):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    account_id = int(request.path_params["id"])
    data = await request.json()
    user_ids = [int(u) for u in data.get("user_ids", [])]
    with db() as conn:
        if not conn.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone():
            return JSONResponse({"error": "compte introuvable"}, status_code=404)
        conn.execute("DELETE FROM account_shares WHERE account_id = ?", (account_id,))
        for uid in user_ids:
            if conn.execute("SELECT 1 FROM users WHERE id = ?", (uid,)).fetchone():
                conn.execute("INSERT OR IGNORE INTO account_shares (account_id, user_id) VALUES (?, ?)",
                             (account_id, uid))
    return JSONResponse({"ok": True})

# ------------------------------------------------------------- page d'administration

ADMIN_HTML = """<!DOCTYPE html>
<html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Assistant IA - Comptes &amp; envois</title>
<style>
 :root{--bg:#f4f6fb;--card:#fff;--acc:#d9463c;--ok:#177245;--err:#b3261e;--txt:#1b2330}
 *{box-sizing:border-box} body{font-family:system-ui,sans-serif;background:var(--bg);color:var(--txt);margin:0;padding:24px}
 h1{font-size:1.3rem} h1 span{color:var(--acc)} h2{font-size:1.05rem;margin-top:26px}
 .card{background:var(--card);border-radius:14px;padding:20px;max-width:800px;margin:0 auto 20px;box-shadow:0 2px 10px rgba(0,0,0,.06)}
 label{display:block;font-size:.85rem;margin:10px 0 4px;font-weight:600}
 input,textarea{width:100%;padding:10px;border:1px solid #ccd;border-radius:8px;font-size:1rem}
 textarea{min-height:110px;font-family:monospace;font-size:.85rem}
 .row{display:flex;gap:12px;flex-wrap:wrap}.row>div{flex:1;min-width:160px}
 button{background:var(--acc);color:#fff;border:0;border-radius:8px;padding:10px 18px;font-size:1rem;cursor:pointer;margin-top:14px}
 button.sec{background:#e7eaf2;color:var(--txt)} button.warn{background:#b3261e;color:#fff}
 .acc{border:1px solid #e2e6f0;border-radius:10px;padding:14px;margin:8px 0}
 .acc .head{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap}
 .collapsible{display:none;margin-top:12px}
 .acc.open .collapsible{display:block}
 .status{font-size:.85rem;margin-top:6px;white-space:pre-wrap}
 .ok{color:var(--ok)} .err{color:var(--err)} .hint{font-size:.8rem;color:#667}
 .pend{border:1px solid #f0d7a1;background:#fdf8ec;border-radius:10px;padding:12px;margin:8px 0}
 .pend pre{background:#fff;border:1px solid #eee;border-radius:8px;padding:10px;white-space:pre-wrap;font-size:.8rem;max-height:200px;overflow:auto}
 #login{max-width:380px;text-align:center}
</style></head><body>
<div id="login" class="card">
  <h1>Assistant IA <span>Avenir Service</span> - Administration</h1>
  <label>Mot de passe administrateur</label>
  <input type="password" id="pw" placeholder="Mot de passe">
  <button onclick="login()">Ouvrir</button>
  <p class="hint">Gestion des comptes e-mail, signatures et envois en attente de l'assistant IA.</p>
</div>
<div id="app" style="display:none">
<div class="card">
  <h1>Envois en attente de confirmation</h1>
  <div id="pending"></div>
</div>
<div class="card">
  <h1>Comptes e-mail &amp; agendas</h1>
  <div id="list"></div>
  <h2>Ajouter un compte</h2>
  <div class="row"><div><label>Nom du compte</label><input id="f_label" placeholder="ex: Pro, Assistante"></div>
  <div><label>Fuseau</label><input id="f_tz" value="+01:00"></div></div>
  <div class="row"><div><label>Serveur mail (IMAP/SMTP)</label><input id="f_host" placeholder="mail.avenir-service.fr"></div>
  <div><label>Adresse e-mail</label><input id="f_user" placeholder="contact@avenir-service.fr"></div></div>
  <label>Mot de passe e-mail</label><input id="f_pass" type="password">
  <div class="row"><div><label>URL CalDAV (facultatif)</label><input id="f_curl" placeholder="https://serveur.o2switch.net:2080"></div>
  <div><label>Calendrier</label><input id="f_cal" placeholder="calendar"></div></div>
  <button onclick="addAccount()">Ajouter</button>
  <p class="hint">IMAP/SMTP : onglet « Configurer un client de messagerie » du webmail o2switch. CalDAV : cPanel, « Configurer les calendriers et les contacts ».</p>
</div>
<div class="card">
  <h1>Utilisateurs MCP (connecteurs Le Chat)</h1>
  <div id="users"></div>
  <div class="row"><div><label>Nouvel utilisateur</label><input id="f_user_label" placeholder="ex: melodie"></div>
  <div style="min-width:220px"><button onclick="addUser()">Créer</button></div></div>
  <p class="hint">Le token Bearer n'est affiché qu'à la création : collez-le dans le connecteur MCP du Le Chat de cet utilisateur. URL commune : <b>/mcp</b>.</p>
  <p id="new-token" class="status ok"></p>
</div>
</div>
<script>
let PW='';
const api=(p,opt={})=>fetch(p,{...opt,headers:{'X-Admin-Password':PW,'Content-Type':'application/json',...(opt.headers||{})}}).then(async r=>{if(r.status===401){alert('Mot de passe incorrect');throw 0}return r.json()});
async function login(){PW=document.getElementById('pw').value;try{await refresh();document.getElementById('login').style.display='none';document.getElementById('app').style.display='block'}catch(e){}}
async function refresh(){
  const pend=await api('/api/pending');const pe=document.getElementById('pending');
  pe.innerHTML=pend.length?'':'<p class="hint">Aucun envoi en attente.</p>';
  for(const p of pend){const d=document.createElement('div');d.className='pend';
    d.innerHTML=`<div><b>${p.code}</b> - ${p.label} vers <b>${p.to_addr}</b><br><i>${p.subject}</i><pre>${p.body.replace(/</g,'&lt;')}</pre></div><button class="warn" onclick="cancelPend('${p.code}')">Annuler cet envoi</button>`;
    pe.appendChild(d)}
  const accs=await api('/api/accounts');const el=document.getElementById('list');
  el.innerHTML=accs.length?'':'<p>Aucun compte pour le moment.</p>';
  for(const a of accs){const d=document.createElement('div');d.className='acc';d.id='acc'+a.id;
    d.innerHTML=`
    <div class="head"><div><b>${a.label}</b> - ${a.mail_user}${a.enabled?'':' (désactivé)'}<div class="status" id="st${a.id}"></div></div>
    <div><button class="sec" onclick="test(${a.id})">Tester</button> <button class="sec" onclick="toggle(${a.id})">Signature / logo</button> <button class="sec" onclick="del(${a.id})">Supprimer</button> <button class="sec" onclick="toggleShare(${a.id})">Partager</button></div></div>
    <div class="collapsible">
      <label>Signature HTML (logo, coordonnées - ajoutée à chaque e-mail envoyé)</label>
      <textarea id="sig${a.id}" placeholder="&lt;p&gt;Fabienne XXX&lt;br&gt;Avenir Service - 06 XX XX XX XX&lt;br&gt;avenir-service.fr&lt;/p&gt;">${(a.signature_html||'').replace(/</g,'&lt;')}</textarea>
      <label>Logo de la signature (image ${a.has_logo?'déjà enregistrée':''})</label>
      <input type="file" accept="image/png,image/jpeg" onchange="logo(${a.id},this)">
      <button onclick="saveSig(${a.id})">Enregistrer la signature</button>
    </div>
    <div class="collapsible" id="share${a.id}"><label>Utilisateurs autorisés sur ce compte</label><div id="share-list${a.id}"></div>
      <button onclick="saveShares(${a.id})">Enregistrer le partage</button></div>`;
    el.appendChild(d)}
  renderUsers();
}
async function test(id){const st=document.getElementById('st'+id);st.textContent='Test en cours...';st.className='status';const r=await api('/api/accounts/'+id+'/test',{method:'POST'});st.textContent='IMAP : '+r.imap+'\\nSMTP : '+r.smtp+'\\nCalDAV : '+r.caldav;st.className='status '+(r.imap==='OK'?'ok':'err')}
async function del(id){if(!confirm('Supprimer ce compte ?'))return;await api('/api/accounts/'+id,{method:'DELETE'});refresh()}
async function cancelPend(code){if(!confirm('Annuler cet envoi en attente ?'))return;await api('/api/pending/'+code+'/cancel',{method:'POST'});refresh()}
function toggle(id){document.getElementById('acc'+id).classList.toggle('open')}
async function saveSig(id){const sig=document.getElementById('sig'+id).value;const r=await api('/api/accounts/'+id,{method:'PUT',body:JSON.stringify({signature_html:sig})});if(r.error)alert(r.error);else{alert('Signature enregistrée');refresh()}}
async function logo(id,input){const f=input.files[0];if(!f)return;const b64=await new Promise(res=>{const r=new FileReader();r.onload=()=>res(r.result.split(',')[1]);r.readAsDataURL(f)});
  const r=await api('/api/accounts/'+id,{method:'PUT',body:JSON.stringify({logo_base64:b64,logo_mime:f.type})});if(r.error)alert(r.error);else alert('Logo enregistré')}
async function renderUsers(){
  const users=await api('/api/users');const el=document.getElementById('users');
  el.innerHTML=users.length?'':'<p>Aucun utilisateur.</p>';
  for(const u of users){const d=document.createElement('div');d.className='acc';
    const actions=u.is_admin?'':'<button class="sec" onclick="regenUser('+u.id+')">Régénérer le token</button> <button class="sec" onclick="toggleUser('+u.id+','+(u.enabled?0:1)+')">'+(u.enabled?'Désactiver':'Activer')+'</button> <button class="sec" onclick="delUser('+u.id+')">Supprimer</button>';
    d.innerHTML='<div class="head"><div><b>'+u.label+'</b>'+(u.is_admin?' (super-admin)':'')+(u.enabled?'':' (désactivé)')+'</div><div>'+actions+'</div></div>';
    el.appendChild(d)}
}
async function addUser(){const r=await api('/api/users',{method:'POST',body:JSON.stringify({label:document.getElementById('f_user_label').value})});
  if(r.error){alert(r.error);return}
  document.getElementById('new-token').textContent='Token de '+r.label+' (à copier maintenant) : '+r.token;
  renderUsers()}
async function regenUser(id){const r=await api('/api/users/'+id+'/regenerate',{method:'POST'});
  if(r.error){alert(r.error);return}
  document.getElementById('new-token').textContent='Nouveau token (à copier maintenant) : '+r.token;renderUsers()}
async function toggleUser(id,enabled){await api('/api/users/'+id,{method:'PUT',body:JSON.stringify({enabled})});renderUsers()}
async function delUser(id){if(!confirm('Supprimer cet utilisateur ? Ses partages seront supprimés.'))return;await api('/api/users/'+id,{method:'DELETE'});renderUsers()}
async function toggleShare(id){const el=document.getElementById('acc'+id);el.classList.toggle('open');
  const [users,shares]=await Promise.all([api('/api/users'),api('/api/accounts/'+id+'/shares')]);
  const box=document.getElementById('share-list'+id);box.innerHTML='';
  const shared=new Set(shares.map(s=>s.id));
  for(const u of users){if(u.is_admin)continue;
    const cb=document.createElement('input');cb.type='checkbox';cb.checked=shared.has(u.id);cb.id='sh'+id+'_'+u.id;cb.style.width='auto';
    const lab=document.createElement('label');lab.style.display='inline';lab.textContent=' '+u.label;
    const row=document.createElement('div');row.append(cb,lab);box.appendChild(row)}}
async function saveShares(id){const users=await api('/api/users');
  const ids=users.filter(u=>{const cb=document.getElementById('sh'+id+'_'+u.id);return cb&&cb.checked}).map(u=>u.id);
  const r=await api('/api/accounts/'+id+'/shares',{method:'PUT',body:JSON.stringify({user_ids:ids})});
  if(r.error)alert(r.error);else alert('Partage enregistré')}
async function addAccount(){const v=id=>document.getElementById(id).value;const body={label:v('f_label'),mail_host:v('f_host'),mail_user:v('f_user'),mail_password:v('f_pass'),caldav_url:v('f_curl'),caldav_calendar:v('f_cal')||'calendar',tz_offset:v('f_tz')||'+01:00'};const r=await api('/api/accounts',{method:'POST',body:JSON.stringify(body)});if(r.error){alert(r.error);return}refresh()}
setInterval(refresh,30000);
</script></body></html>"""

async def admin_page(request: Request):
    return HTMLResponse(ADMIN_HTML)

# ------------------------------------------------------------------------ assemblage

init_db()

mcp_app = mcp.streamable_http_app()

class AuthASGIMiddleware:
    """Bearer token obligatoire pour /mcp (résolu en user), mot de passe admin pour /api.
    Middleware ASGI pur : le contextvar posé ici est propagé aux outils MCP (même tâche)."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "")
            # en-têtes HTTP en latin-1 (les mots de passe accentués cassent l'utf-8)
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            if path.startswith("/mcp"):
                token = headers.get("authorization", "")
                token = token[7:] if token.startswith("Bearer ") else ""
                user = user_for_token(token)
                if user is None:
                    resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                    await resp(scope, receive, send)
                    return
                _current_user.set(user)
            elif path.startswith("/api") and headers.get("x-admin-password") != ADMIN_PASSWORD:
                resp = JSONResponse({"error": "unauthorized"}, status_code=401)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)

from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app):
    # démarre le gestionnaire de sessions streamable HTTP du MCP (l'app montée
    # à la racine n'hérite pas du lifespan de l'application parente)
    async with mcp.session_manager.run():
        yield

app = Starlette(routes=[
    Route("/admin", admin_page),
    Route("/api/accounts", accounts_api, methods=["GET"]),
    Route("/api/accounts", account_create, methods=["POST"]),
    Route("/api/accounts/{id}", account_delete, methods=["DELETE"]),
    Route("/api/accounts/{id}", account_update, methods=["PUT"]),
    Route("/api/accounts/{id}/test", account_test, methods=["POST"]),
    Route("/api/pending", pending_api, methods=["GET"]),
    Route("/api/pending/{code}/cancel", pending_cancel, methods=["POST"]),
    Route("/api/users", users_api, methods=["GET"]),
    Route("/api/users", user_create, methods=["POST"]),
    Route("/api/users/{id}", user_update, methods=["PUT"]),
    Route("/api/users/{id}", user_delete, methods=["DELETE"]),
    Route("/api/users/{id}/regenerate", user_regenerate, methods=["POST"]),
    Route("/api/accounts/{id}/shares", shares_get, methods=["GET"]),
    Route("/api/accounts/{id}/shares", shares_put, methods=["PUT"]),
    Mount("/", app=mcp_app),
], lifespan=lifespan)
app = AuthASGIMiddleware(app)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("MCP_PORT", "8080")))
