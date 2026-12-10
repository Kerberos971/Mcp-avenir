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

# ------------------------------------------------------------------ configuration

MCP_TOKEN = os.environ["MCP_TOKEN"]
ADMIN_PASSWORD = os.environ["ADMIN_PASSWORD"]
DATA_DIR = os.environ.get("DATA_DIR", "/data")
DB_PATH = os.path.join(DATA_DIR, "mcp.db")

mcp = FastMCP("mail-agenda-o2switch")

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

def get_account(label: Optional[str] = None) -> sqlite3.Row:
    with db() as conn:
        if label:
            row = conn.execute("SELECT * FROM accounts WHERE label = ? AND enabled = 1", (label,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM accounts WHERE enabled = 1 ORDER BY id LIMIT 1").fetchone()
        if not row:
            raise RuntimeError(
                "Aucun compte configuré." if not label else f"Compte « {label} » introuvable. "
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
            imap.append(folder, "", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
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
            imap.append(folder, r"\Seen", imaplib.Time2Internaldate(time.time()), msg.as_bytes())
        finally:
            imap.logout()
    except Exception:
        pass

# ------------------------------------------------------------------ outils MCP : lecture

@mcp.tool()
def list_emails(account: str = "", folder: str = "INBOX", filter: str = "unread", limit: int = 15) -> str:
    """Liste les e-mails d'un compte. filter : 'unread', 'all', 'today' ou 'from:adresse'."""
    acc = get_account(account or None)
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
        imap.select(folder, readonly=True)
        typ, data = imap.uid("search", None, criteria)
        uids = (data[0].split() if data and data[0] else [])[-limit:]
        results = []
        for uid in reversed(uids):
            typ, fdata = imap.uid("fetch", str(uid), "(RFC822)")
            if typ == "OK" and fdata and fdata[0]:
                msg = email.message_from_bytes(fdata[0][1], policy=policy.default)
                results.append(_summary(msg, int(uid)))
        return json.dumps(results, ensure_ascii=False, indent=1)
    finally:
        imap.logout()

@mcp.tool()
def search_emails(query: str, account: str = "", folder: str = "INBOX", limit: int = 20) -> str:
    """Recherche plein texte (objet, expéditeur, corps) dans les 200 derniers e-mails."""
    acc = get_account(account or None)
    imap = _imap(acc)
    try:
        imap.select(folder, readonly=True)
        typ, data = imap.uid("search", None, "ALL")
        uids = (data[0].split() if data and data[0] else [])[-200:]
        q = query.lower()
        results = []
        for uid in reversed(uids):
            typ, fdata = imap.uid("fetch", str(uid), "(RFC822)")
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
    acc = get_account(account or None)
    imap = _imap(acc)
    try:
        imap.select(folder, readonly=not mark_seen)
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
    acc = get_account(account or None)
    imap = _imap(acc)
    try:
        imap.select(folder, readonly=True)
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
                except UnicodeDecodeError:                    continue
        if mimetype.startswith("image/"):
            if os.environ.get("MISTRAL_API_KEY"):
                return _ocr_mistral(payload, filename, max_chars)
            return "Image jointe : définissez MISTRAL_API_KEY pour activer l'OCR."
        return (f"Format non supporté pour la lecture : {filename} ({mimetype}). "
                "Formats lus : PDF, DOCX, XLSX, CSV, texte, images (OCR si MISTRAL_API_KEY).")
    except Exception as e:
        return f"Erreur de lecture de {filename} : {e}"

def _truncate(text: str, filename: str, max_chars: int) -> str:
    """Tronque un texte extrait de pièce jointe à max_chars caractères."""
    if len(text) <= max_chars:
        return text
    return (text[:max_chars]
            + f"\n… [tronqué à {max_chars} caractères sur {len(text)} au total "
              f"— pièce « {filename} » ; augmentez max_chars pour lire la suite]")

def _ocr_mistral(payload: bytes, filename: str, max_chars: int) -> str:
    """OCR d'un PDF scanné ou d'une image via l'API Mistral (MISTRAL_API_KEY)."""
    import base64
    import urllib.request
    api_key = os.environ.get("MISTRAL_API_KEY")
    if not api_key:
        return "OCR indisponible : MISTRAL_API_KEY non définie."
    lower = (filename or "").lower()
    mime = "application/pdf" if lower.endswith(".pdf") else "image/png"
    data_url = f"data:{mime};base64," + base64.b64encode(payload).decode()
    body = json.dumps({
        "model": "mistral-ocr-latest",
        "document": {"type": "document_url", "document_url": data_url},
    }).encode()
    req = urllib.request.Request(
        "https://api.mistral.ai/v1/ocr",
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            result = json.loads(resp.read().decode())
        text = "\n".join(page.get("markdown", "") for page in result.get("pages", []))
        return _truncate(text.strip() or "OCR : aucun texte reconnu.", filename, max_chars)
    except Exception as e:
        return f"Erreur OCR Mistral pour {filename} : {e}"

# ------------------------------------------------------------------ outils MCP : envoi

def _do_confirm(code: str) -> str:
    """Envoie réellement l'e-mail en attente (logique métier, sans couche MCP)."""
    with db() as conn:
        row = conn.execute("SELECT * FROM pending_sends WHERE code = ?", (code,)).fetchone()
    if not row:
        return json.dumps({"statut": "ERREUR", "detail": f"Code {code} introuvable (déjà confirmé, annulé ou expiré)."}, ensure_ascii=False)
    expires = datetime.fromisoformat(row["expires_at"])
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if datetime.now(timezone.utc) > expires:
        with db() as conn:
            conn.execute("DELETE FROM pending_sends WHERE code = ?", (code,))
        return json.dumps({"statut": "ERREUR", "detail": f"Code {code} expiré (plus de 48 h). Repréparez l'e-mail avec prepare_send / prepare_reply."}, ensure_ascii=False)
    with db() as conn:
        acc = conn.execute("SELECT * FROM accounts WHERE id = ?", (row["account_id"],)).fetchone()
    if not acc:
        return json.dumps({"statut": "ERREUR", "detail": "Compte associé introuvable."}, ensure_ascii=False)
    msg = _compose(acc, row["body"], row["subject"], row["to_addr"], cc=row["cc"],
                   bcc=row["bcc"], in_reply_to=row["in_reply_to"], references=row["references_"])
    smtp = _smtp(acc)
    try:
        smtp.send_message(msg)
    finally:
        smtp.quit()
    _save_sent_copy(acc, msg)
    with db() as conn:
        conn.execute("DELETE FROM pending_sends WHERE code = ?", (code,))
    return json.dumps({
        "statut": "ENVOYE",
        "code": code,
        "de": acc["mail_user"],
        "a": row["to_addr"],
        "objet": row["subject"],
        "archive_dans": "Sent (best-effort)",
    }, ensure_ascii=False, indent=1)

def _do_cancel(code: str) -> str:
    """Annule un envoi en attente (logique métier, sans couche MCP)."""
    with db() as conn:
        cur = conn.execute("DELETE FROM pending_sends WHERE code = ?", (code,))
    if cur.rowcount:
        return json.dumps({"statut": "ANNULE", "code": code}, ensure_ascii=False)
    return json.dumps({"statut": "ERREUR", "detail": f"Code {code} introuvable."}, ensure_ascii=False)

def _pending_list() -> list:
    """Envois en attente non expirés (purge au passage les expirés)."""
    now = datetime.now(timezone.utc)
    with db() as conn:
        rows = conn.execute("SELECT * FROM pending_sends ORDER BY created_at").fetchall()
    out = []
    for row in rows:
        expires = datetime.fromisoformat(row["expires_at"])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires < now:
            with db() as conn:
                conn.execute("DELETE FROM pending_sends WHERE code = ?", (row["code"],))
            continue
        out.append({
            "code": row["code"], "compte_id": row["account_id"], "type": row["kind"],
            "a": row["to_addr"], "cc": row["cc"], "objet": row["subject"],
            "corps": row["body"], "cree_le": row["created_at"], "expire_le": row["expires_at"],
        })
    return out

@mcp.tool()
def prepare_send(to: str, subject: str, body: str, account: str = "", cc: str = "", bcc: str = "") -> str:
    """Prépare un e-mail SANS l'envoyer : aperçu + code CONF-XXXX, copie dans Brouillons.
    Aucun e-mail ne part sans confirm_send(code) après accord explicite du client."""
    acc = get_account(account or None)
    code = _store_pending(acc, "send", to, subject, body, cc=cc, bcc=bcc)
    msg = _compose(acc, body, subject, to, cc=cc, bcc=bcc)
    _save_draft_copy(acc, msg)
    return _preview(acc, code, to, subject, body, cc)

@mcp.tool()
def prepare_reply(uid: int, body: str, account: str = "", folder: str = "INBOX", cc: str = "") -> str:
    """Prépare une réponse à l'e-mail d'UID donné (sans l'envoyer) : Re:, In-Reply-To, References."""
    acc = get_account(account or None)
    imap = _imap(acc)
    try:
        imap.select(folder, readonly=True)
        typ, data = imap.uid("fetch", str(uid), "(RFC822)")
        if typ != "OK" or not data or not data[0]:
            return "E-mail introuvable."
        msg = email.message_from_bytes(data[0][1], policy=policy.default)
    finally:
        imap.logout()
    to = parseaddr(_decode_hdr(msg.get("From")))[1]
    subject = _decode_hdr(msg.get("Subject")) or ""
    if not subject.lower().startswith("re:"):
        subject = "Re: " + subject
    message_id = msg.get("Message-ID", "")
    code = _store_pending(acc, "reply", to, subject, body, cc=cc,
                          in_reply_to=message_id, references=message_id)
    mail = _compose(acc, body, subject, to, cc=cc, in_reply_to=message_id, references=message_id)
    _save_draft_copy(acc, mail)
    return _preview(acc, code, to, subject, body, cc)

@mcp.tool()
def confirm_send(code: str) -> str:
    """Envoie réellement l'e-mail en attente du code CONF-XXXX (après confirmation explicite)."""
    return _do_confirm(code)

@mcp.tool()
def cancel_send(code: str) -> str:
    """Annule l'envoi en attente du code CONF-XXXX."""
    return _do_cancel(code)

@mcp.tool()
def list_pending() -> str:
    """Liste les envois en attente de confirmation (purge ceux expirés depuis plus de 48 h)."""
    return json.dumps(_pending_list(), ensure_ascii=False, indent=1)

# ------------------------------------------------------------------ outils MCP : agenda

def _calendar(acc: sqlite3.Row):
    """Retourne l'objet calendrier CalDAV du compte (par nom, sinon le premier)."""
    client = DAVClient(url=acc["caldav_url"], username=acc["caldav_user"],
                       password=acc["caldav_password"])
    principal = client.principal()
    calendars = principal.calendars()
    name = (acc["caldav_calendar"] or "calendar").lower()
    for cal in calendars:
        if name in str(cal.name).lower():
            return cal
    if calendars:
        return calendars[0]
    return principal.make_calendar(name=acc["caldav_calendar"] or "calendar")

def _ics_escape(value: str) -> str:
    return (value.replace("\\", "\\\\").replace(";", "\\;")
                 .replace(",", "\\,").replace("\n", "\\n"))

def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")

@mcp.tool()
def list_events(account: str = "", days: int = 30) -> str:
    """Liste les événements CalDAV des prochains `days` jours (défaut 30)."""
    acc = get_account(account or None)
    tz = local_tz(acc["tz_offset"])
    cal = _calendar(acc)
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    end = start + timedelta(days=days + 1)
    results = []
    for ev in cal.date_search(start=start, end=end, expand=True):
        try:
            vevent = ev.vobject_instance.vevent
            dtstart = vevent.dtstart.value
            dtend = getattr(vevent, "dtend", None)
            results.append({
                "uid": str(getattr(vevent, "uid", {}).value if getattr(vevent, "uid", None) else ""),
                "resume": str(getattr(vevent, "summary", {}).value if getattr(vevent, "summary", None) else ""),
                "debut": str(dtstart),
                "fin": str(dtend.value) if dtend is not None else "",
                "lieu": str(getattr(vevent, "location", {}).value if getattr(vevent, "location", None) else ""),
                "description": str(getattr(vevent, "description", {}).value if getattr(vevent, "description", None) else ""),
            })
        except Exception:
            continue
    results.sort(key=lambda e: e["debut"])
    return json.dumps(results, ensure_ascii=False, indent=1)

@mcp.tool()
def create_event(summary: str, start: str, end: str, account: str = "",
                 description: str = "", location: str = "") -> str:
    """Crée un événement dans l'agenda CalDAV du compte.
    start / end : 'YYYY-MM-DD' ou 'YYYY-MM-DD HH:MM' (fuseau du compte)."""
    acc = get_account(account or None)
    tz = local_tz(acc["tz_offset"])
    dt_start = _parse_date(start, tz)
    dt_end = _parse_date(end, tz)
    if dt_end <= dt_start:
        raise ValueError("La fin doit être après le début.")
    uid = make_msgid(domain="mcp-avenir.local").strip("<>")
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//mcp-avenir//FR\r\n"
        "BEGIN:VEVENT\r\n"
        f"UID:{uid}\r\n"
        f"DTSTAMP:{_fmt_utc(datetime.now(timezone.utc))}\r\n"
        f"DTSTART:{_fmt_utc(dt_start)}\r\n"
        f"DTEND:{_fmt_utc(dt_end)}\r\n"
        f"SUMMARY:{_ics_escape(summary)}\r\n"
        + (f"DESCRIPTION:{_ics_escape(description)}\r\n" if description else "")
        + (f"LOCATION:{_ics_escape(location)}\r\n" if location else "")
        + "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    cal = _calendar(acc)
    cal.save_event(ics)
    return json.dumps({
        "statut": "EVENEMENT CREE",
        "compte": acc["label"],
        "calendrier": acc["caldav_calendar"],
        "resume": summary,
        "debut": dt_start.isoformat(),
        "fin": dt_end.isoformat(),
        "uid": uid,
    }, ensure_ascii=False, indent=1)

@mcp.tool()
def account_test(account: str = "") -> str:
    """Diagnostic d'un compte : IMAP 993, SMTP 465, dossiers Brouillons/Sent réels, calendriers CalDAV."""
    acc = get_account(account or None)
    rapport = {"compte": acc["label"], "mail_user": acc["mail_user"], "mail_host": acc["mail_host"]}
    try:
        imap = _imap(acc)
        try:
            rapport["imap_993"] = "OK"
            rapport["dossier_brouillons"] = _find_folder(imap, ("draft", "brouillon")) or "NON TROUVE"
            rapport["dossier_sent"] = _find_folder(imap, ("sent", "envoy")) or "NON TROUVE"
            typ, data = imap.list()
            rapport["dossiers_bruts"] = [re.search(rb' "?([^" /]+)"?$', l or b"").group(1).decode()
                                         for l in (data or []) if re.search(rb' "?([^" /]+)"?$', l or b"")]
        finally:
            imap.logout()
    except Exception as e:
        rapport["imap_993"] = f"ECHEC : {e}"
    try:
        smtp = _smtp(acc)
        smtp.quit()
        rapport["smtp_465"] = "OK"
    except Exception as e:
        rapport["smtp_465"] = f"ECHEC : {e}"
    if acc["caldav_url"]:
        try:
            client = DAVClient(url=acc["caldav_url"], username=acc["caldav_user"],
                               password=acc["caldav_password"])
            calendars = client.principal().calendars()
            rapport["caldav"] = "OK"
            rapport["calendriers_disponibles"] = [str(c.name) for c in calendars]
            rapport["calendrier_configure"] = acc["caldav_calendar"]
        except Exception as e:
            rapport["caldav"] = f"ECHEC : {e}"
    return json.dumps(rapport, ensure_ascii=False, indent=1)

# ------------------------------------------------------------------ API d'administration

import hmac
import hashlib

def _admin_token() -> str:
    return hmac.new(MCP_TOKEN.encode(), ADMIN_PASSWORD.encode(), hashlib.sha256).hexdigest()

def _admin_ok(request: Request) -> bool:
    if request.headers.get("authorization", "") == f"Bearer {ADMIN_PASSWORD}":
        return True
    return secrets.compare_digest(request.cookies.get("admin_token", ""), _admin_token())

ACCOUNT_FIELDS = ("label", "mail_host", "mail_user", "mail_password", "caldav_url",
                  "caldav_user", "caldav_password", "caldav_calendar", "tz_offset",
                  "signature_html", "logo_base64", "logo_mime", "enabled")

async def api_login(request: Request):
    data = await request.json()
    if secrets.compare_digest(str(data.get("password", "")), ADMIN_PASSWORD):
        resp = JSONResponse({"ok": True})
        resp.set_cookie("admin_token", _admin_token(), httponly=True, samesite="lax")
        return resp
    return JSONResponse({"ok": False, "detail": "Mot de passe incorrect."}, status_code=401)

async def api_accounts_list(request: Request):
    if not _admin_ok(request):
        return JSONResponse({"detail": "Non autorisé"}, status_code=401)
    with db() as conn:
        rows = conn.execute("SELECT * FROM accounts ORDER BY id").fetchall()
    out = [{k: row[k] for k in row.keys() if k != "mail_password"} for row in rows]
    return JSONResponse(out)

async def api_account_create(request: Request):
    if not _admin_ok(request):
        return JSONResponse({"detail": "Non autorisé"}, status_code=401)
    data = await request.json()
    cols = [f for f in ACCOUNT_FIELDS if f in data]
    if "label" not in cols or "mail_host" not in cols or "mail_user" not in cols:
        return JSONResponse({"detail": "label, mail_host et mail_user sont obligatoires."}, status_code=400)
    values = [data.get(f, 1 if f == "enabled" else "") for f in cols]
    with db() as conn:
        try:
            cur = conn.execute(
                f"INSERT INTO accounts ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", values)
        except sqlite3.IntegrityError:
            return JSONResponse({"detail": "Ce label existe déjà."}, status_code=409)
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (cur.lastrowid,)).fetchone()
    return JSONResponse({k: row[k] for k in row.keys() if k != "mail_password"})

async def api_account_update(request: Request):
    if not _admin_ok(request):
        return JSONResponse({"detail": "Non autorisé"}, status_code=401)
    account_id = int(request.path_params["account_id"])
    data = await request.json()
    cols = [f for f in ACCOUNT_FIELDS if f in data]
    if not cols:
        return JSONResponse({"detail": "Aucun champ à mettre à jour."}, status_code=400)
    with db() as conn:
        cur = conn.execute(
            f"UPDATE accounts SET {','.join(f + '=?' for f in cols)} WHERE id = ?",
            [data[f] for f in cols] + [account_id])
        if not cur.rowcount:
            return JSONResponse({"detail": "Compte introuvable."}, status_code=404)
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    return JSONResponse({k: row[k] for k in row.keys() if k != "mail_password"})

async def api_account_delete(request: Request):
    if not _admin_ok(request):
        return JSONResponse({"detail": "Non autorisé"}, status_code=401)
    account_id = int(request.path_params["account_id"])
    with db() as conn:
        cur = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
    if not cur.rowcount:
        return JSONResponse({"detail": "Compte introuvable."}, status_code=404)
    return JSONResponse({"ok": True})

async def api_pending(request: Request):
    if not _admin_ok(request):
        return JSONResponse({"detail": "Non autorisé"}, status_code=401)
    return JSONResponse(_pending_list())

async def api_pending_confirm(request: Request):
    if not _admin_ok(request):
        return JSONResponse({"detail": "Non autorisé"}, status_code=401)
    return JSONResponse(json.loads(_do_confirm(request.path_params["code"])))

async def api_pending_cancel(request: Request):
    if not _admin_ok(request):
        return JSONResponse({"detail": "Non autorisé"}, status_code=401)
    return JSONResponse(json.loads(_do_cancel(request.path_params["code"])))

api_routes = [
    Route("/login", api_login, methods=["POST"]),
    Route("/accounts", api_accounts_list, methods=["GET"]),
    Route("/accounts", api_account_create, methods=["POST"]),
    Route("/accounts/{account_id}", api_account_update, methods=["PUT"]),
    Route("/accounts/{account_id}", api_account_delete, methods=["DELETE"]),
    Route("/pending", api_pending, methods=["GET"]),
    Route("/pending/{code}/confirm", api_pending_confirm, methods=["POST"]),
    Route("/pending/{code}/cancel", api_pending_cancel, methods=["POST"]),
]

# ------------------------------------------------------------------ page /admin

ADMIN_PAGE = """<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<title>MCP Avenir — Administration</title>
<style>
 body{font-family:Arial,sans-serif;max-width:960px;margin:24px auto;padding:0 12px;color:#1b2330}
 h1{font-size:22px} h2{font-size:17px;margin-top:28px}
 table{border-collapse:collapse;width:100%;font-size:13px}
 th,td{border:1px solid #d5dbe3;padding:6px 8px;text-align:left;vertical-align:top}
 th{background:#f2f5f9}
 input,textarea,select{font-size:13px;padding:5px 6px;margin:2px 0;width:100%;box-sizing:border-box}
 button{padding:6px 12px;font-size:13px;cursor:pointer}
 .ligne{display:flex;gap:8px}.ligne>*{flex:1}
 #login{max-width:340px;margin-top:60px}
 .ok{color:#0a7d32}.err{color:#b3261e}
 code{background:#f2f5f9;padding:1px 5px}
</style>
</head>
<body>
<div id="login">
  <h1>MCP Avenir — Admin</h1>
  <p>Mot de passe administrateur :</p>
  <input type="password" id="pwd"><br>
  <button onclick="login()">Se connecter</button>
  <p id="login-msg" class="err"></p>
</div>
<div id="app" style="display:none">
  <h1>MCP Avenir — Administration</h1>
  <h2>Comptes mail / agenda</h2>
  <table id="comptes"><thead><tr>
    <th>Label</th><th>Serveur mail</th><th>Utilisateur</th><th>CalDAV</th><th>Calendrier</th><th>TZ</th><th>Actif</th><th></th>
  </tr></thead><tbody></tbody></table>
  <h2>Nouveau compte</h2>
  <div class="ligne"><input id="f-label" placeholder="label (ex. avenir)"><input id="f-mail_host" placeholder="mail.host o2switch"></div>
  <div class="ligne"><input id="f-mail_user" placeholder="adresse e-mail"><input id="f-mail_password" type="password" placeholder="mot de passe mail"></div>
  <div class="ligne"><input id="f-caldav_url" placeholder="https://serveur.o2switch.net:2080"><input id="f-caldav_user" placeholder="user CalDAV"><input id="f-caldav_password" type="password" placeholder="mot de passe CalDAV"></div>
  <div class="ligne"><input id="f-caldav_calendar" placeholder="nom du calendrier" value="calendar"><input id="f-tz_offset" value="-04:00" style="max-width:90px"></div>
  <textarea id="f-signature_html" rows="4" placeholder="Signature HTML (logo géré automatiquement en cid:mcp-logo)"></textarea>
  <div class="ligne"><input id="f-logo_file" type="file" accept="image/*" style="flex:2"><button onclick="creerCompte()">Ajouter le compte</button></div>
  <p id="compte-msg"></p>
  <h2>Envois en attente de confirmation</h2>
  <table id="pending"><thead><tr><th>Code</th><th>Type</th><th>À</th><th>Objet</th><th>Expire le</th><th></th></tr></thead><tbody></tbody></table>
  <p><button onclick="rafraichir()">Rafraîchir</button></p>
</div>
<script>
let logoB64 = "", logoMime = "";
document.getElementById('f-logo_file').addEventListener('change', e => {
  const f = e.target.files[0]; if (!f) return;
  logoMime = f.type; const r = new FileReader();
  r.onload = () => { logoB64 = r.result.split(',')[1]; };
  r.readAsDataURL(f);
});
async function api(path, opts = {}) {
  const r = await fetch('/api' + path, opts);
  if (r.status === 401 && path !== '/login') { document.getElementById('login').style.display='block'; document.getElementById('app').style.display='none'; throw new Error('401'); }
  return r;
}
async function login() {
  const r = await fetch('/api/login', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({password: document.getElementById('pwd').value})});
  if (r.ok) { document.getElementById('login').style.display='none'; document.getElementById('app').style.display='block'; rafraichir(); }
  else document.getElementById('login-msg').textContent = 'Mot de passe incorrect.';
}
async function rafraichir() {
  const comptes = await (await api('/accounts')).json();
  const tb = document.querySelector('#comptes tbody'); tb.innerHTML = '';
  for (const c of comptes) {
    const tr = document.createElement('tr');
    tr.innerHTML = `<td>${c.label}</td><td>${c.mail_host}</td><td>${c.mail_user}</td><td>${c.caldav_url}</td><td>${c.caldav_calendar}</td><td>${c.tz_offset}</td><td>${c.enabled ? 'oui' : 'non'}</td>`;
    const td = document.createElement('td');
    const del = document.createElement('button'); del.textContent = 'Supprimer';
    del.onclick = async () => { await api('/accounts/' + c.id, {method:'DELETE'}); rafraichir(); };
    const off = document.createElement('button'); off.textContent = c.enabled ? 'Désactiver' : 'Activer';
    off.onclick = async () => { await api('/accounts/' + c.id, {method:'PUT', headers:{'Content-Type':'application/json'}, body: JSON.stringify({enabled: c.enabled ? 0 : 1})}); rafraichir(); };
    td.append(off, ' ', del); tr.append(td); tb.append(tr);
  }
  const pend = await (await api('/pending')).json();
  const pb = document.querySelector('#pending tbody'); pb.innerHTML = '';
  for (const p of pend) {
    const tr = document.createElement('tr');
    tr.innerHTML = `<td><code>${p.code}</code></td><td>${p.type}</td><td>${p.a}</td><td></td><td>${p.expire_le}</td>`;
    tr.children[3].textContent = p.objet;
    const td = document.createElement('td');
    const ok = document.createElement('button'); ok.textContent = 'Confirmer envoi';
    ok.onclick = async () => { await api(`/pending/${p.code}/confirm`, {method:'POST'}); rafraichir(); };
    const ko = document.createElement('button'); ko.textContent = 'Annuler';
    ko.onclick = async () => { await api(`/pending/${p.code}/cancel`, {method:'POST'}); rafraichir(); };
    td.append(ok, ' ', ko); tr.append(td); pb.append(tr);
  }
}
async function creerCompte() {
  const body = {
    label: document.getElementById('f-label').value,
    mail_host: document.getElementById('f-mail_host').value,
    mail_user: document.getElementById('f-mail_user').value,
    mail_password: document.getElementById('f-mail_password').value,
    caldav_url: document.getElementById('f-caldav_url').value,
    caldav_user: document.getElementById('f-caldav_user').value,
    caldav_password: document.getElementById('f-caldav_password').value,
    caldav_calendar: document.getElementById('f-caldav_calendar').value,
    tz_offset: document.getElementById('f-tz_offset').value,
    signature_html: document.getElementById('f-signature_html').value,
    logo_base64: logoB64, logo_mime: logoMime, enabled: 1
  };
  const r = await api('/accounts', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  const msg = document.getElementById('compte-msg');
  if (r.ok) { msg.className = 'ok'; msg.textContent = 'Compte ajouté.'; rafraichir(); }
  else { msg.className = 'err'; msg.textContent = 'Erreur : ' + JSON.stringify(await r.json()); }
}
</script>
</body>
</html>
"""

async def admin_page(request: Request):
    if not _admin_ok(request):
        return HTMLResponse(ADMIN_PAGE)  # la page contient le formulaire de login
    return HTMLResponse(ADMIN_PAGE)

# ------------------------------------------------------------------ montage ASGI

async def mcp_asgi(scope, receive, send):
    """Garde-fou : /mcp exige l'en-tête Authorization: Bearer MCP_TOKEN."""
    if scope["type"] == "http" and scope.get("path", "").startswith("/mcp"):
        headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
        if headers.get("authorization", "") != f"Bearer {MCP_TOKEN}":
            response = JSONResponse({"jsonrpc": "2.0", "error": {"code": -32001, "message": "Non autorisé : Bearer MCP_TOKEN requis."}}, status_code=401)
            await response(scope, receive, send)
            return
    await _MCP_APP(scope, receive, send)

_MCP_APP = None  # initialisé dans build_app() (crée aussi le session_manager)

def build_app() -> Starlette:
    from contextlib import asynccontextmanager
    global _MCP_APP
    _MCP_APP = mcp.streamable_http_app()

    @asynccontextmanager
    async def _lifespan(app):
        # démarre le gestionnaire de sessions streamable HTTP du MCP
        async with mcp.session_manager.run():
            yield

    api_app = Starlette(routes=api_routes)
    return Starlette(routes=[
        Route("/admin", admin_page, methods=["GET"]),
        Mount("/api", app=api_app),
        Mount("/", app=mcp_asgi),
    ], lifespan=_lifespan)

def main():
    init_db()
    import uvicorn
    port = int(os.environ.get("MCP_PORT", "8080"))
    uvicorn.run(build_app(), host="0.0.0.0", port=port)

if __name__ == "__main__":
    main()
