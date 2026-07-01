#!/usr/bin/env python3
"""
Gmail connector per Hermes — server MCP (stdio).

Collega UNA singola casella Gmail via IMAP/SMTP usando una App Password.
Nessuna credenziale è scritta nel codice: tutto arriva da variabili d'ambiente.

Strumenti esposti (MCP tools):
  - list_new_emails : elenca le email in arrivo NON ancora etichettate 'Hermes/Processed'
  - get_email       : legge il contenuto completo di una email
  - list_labels     : elenca le etichette/cartelle Gmail
  - apply_label     : applica un'etichetta a una email (senza spostarla)
  - remove_label    : rimuove un'etichetta da una email
  - mark_processed  : scorciatoia per applicare 'Hermes/Processed'
  - create_draft    : crea una BOZZA in Gmail (cartella Bozze)
  - send_email      : INVIA una email  <-- da DISABILITARE sull'agente di monitoraggio

Uso:
  Selftest:    python gmail_connector.py --selftest
  Server MCP:  python gmail_connector.py

Variabili d'ambiente:
  GMAIL_ADDRESS        (obbligatoria)  es. nome@gmail.com
  GMAIL_APP_PASSWORD   (obbligatoria)  App Password a 16 caratteri (spazi ammessi)
  GMAIL_IMAP_HOST      (opzionale)     default imap.gmail.com
  GMAIL_SMTP_HOST      (opzionale)     default smtp.gmail.com
  GMAIL_SMTP_PORT      (opzionale)     default 465 (SSL)
"""

from __future__ import annotations

import email
import email.utils
import imaplib
import os
import re
import smtplib
import ssl
import sys
import time
from email.header import decode_header, make_header
from email.message import EmailMessage

# Gmail può restituire risposte SEARCH enormi: alza il limite di riga di imaplib
# (default 1 MB) per evitare "got more than 1000000 bytes" su caselle molto popolose.
imaplib._MAXLINE = max(getattr(imaplib, "_MAXLINE", 0), 10_000_000)

# Etichetta usata come marcatore "già gestita" (deduplica).
PROCESSED_LABEL = "Hermes/Processed"


# ---------------------------------------------------------------------------
# Configurazione (solo da variabili d'ambiente, mai hardcoded)
# ---------------------------------------------------------------------------

class Config:
    """Configurazione letta una sola volta dall'ambiente."""

    def __init__(self) -> None:
        self.address = os.environ.get("GMAIL_ADDRESS", "").strip()
        # Le App Password si incollano spesso con gli spazi: li togliamo.
        self.app_password = os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "").strip()
        self.imap_host = os.environ.get("GMAIL_IMAP_HOST", "imap.gmail.com").strip()
        self.smtp_host = os.environ.get("GMAIL_SMTP_HOST", "smtp.gmail.com").strip()
        self.smtp_port = int(os.environ.get("GMAIL_SMTP_PORT", "465") or "465")
        # Finestra temporale di ricerca (query Gmail 'newer_than'): limita la scansione
        # alle email recenti ed evita di elaborare tutto lo storico alla prima esecuzione.
        self.search_window = os.environ.get("GMAIL_SEARCH_WINDOW", "2d").strip() or "2d"

    def validate(self) -> None:
        missing = [name for name, val in (
            ("GMAIL_ADDRESS", self.address),
            ("GMAIL_APP_PASSWORD", self.app_password),
        ) if not val]
        if missing:
            raise RuntimeError("Variabili d'ambiente mancanti: " + ", ".join(missing))


def _load_env_file(path: str) -> None:
    """Carica coppie KEY=VALUE da un file nell'ambiente.

    Serve a NON passare i segreti (App Password) a riga di comando: restano in un
    file con permessi 600 e vengono caricati qui all'avvio.
    """
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            os.environ[key.strip()] = value.strip().strip('"').strip("'")


def _maybe_load_env_file() -> None:
    """Se è presente '--env-file PATH' negli argomenti, carica quel file."""
    if "--env-file" in sys.argv:
        idx = sys.argv.index("--env-file")
        if idx + 1 < len(sys.argv):
            _load_env_file(sys.argv[idx + 1])


_maybe_load_env_file()
CFG = Config()


# ---------------------------------------------------------------------------
# Helper generici: decodifica intestazioni, HTML->testo, quoting
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"[ \t\r\f\v]+")
_TAG_RE = re.compile(r"<[^>]+>")


def _err(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def _decode(value: str | None) -> str:
    """Decodifica un'intestazione MIME (=?utf-8?..?=) in testo leggibile."""
    if not value:
        return ""
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _html_to_text(html: str) -> str:
    """Riduce dell'HTML a testo semplice (best-effort, senza dipendenze)."""
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", html)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p\s*>", "\n", text)
    text = _TAG_RE.sub(" ", text)
    for entity, char in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"),
                         ("&gt;", ">"), ("&quot;", '"'), ("&#39;", "'")):
        text = text.replace(entity, char)
    lines = (_WS_RE.sub(" ", ln).strip() for ln in text.splitlines())
    return "\n".join(ln for ln in lines if ln)


def _quote_label(label: str) -> str:
    """Racchiude un'etichetta tra virgolette per X-GM-LABELS."""
    escaped = label.replace("\\", "\\\\").replace('"', '\\"')
    return '"' + escaped + '"'


def _quote_mailbox(name: str) -> str:
    """Quota il nome cartella per APPEND se contiene spazi."""
    if " " in name and not (name.startswith('"') and name.endswith('"')):
        return '"' + name + '"'
    return name


def _last_list_token(line: str) -> str:
    """Estrae il nome cartella (ultimo token quotato) da una riga di LIST."""
    quoted = re.findall(r'"((?:[^"\\]|\\.)*)"', line)
    if quoted:
        return quoted[-1].replace('\\"', '"').replace("\\\\", "\\")
    parts = line.split()
    return parts[-1] if parts else ""


def _part_text(part: email.message.Message) -> str:
    """Decodifica il payload di una parte MIME in stringa."""
    try:
        raw = part.get_payload(decode=True)
        if raw is None:
            return ""
        charset = part.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")
    except Exception:
        return ""


def _body_and_attachments(msg: email.message.Message) -> tuple[str, list[str]]:
    """Estrae il testo del corpo (preferisce text/plain) e i nomi degli allegati."""
    attachments: list[str] = []
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            disposition = str(part.get("Content-Disposition") or "").lower()
            filename = part.get_filename()
            ctype = part.get_content_type()
            if filename or "attachment" in disposition:
                attachments.append(_decode(filename) or ctype)
                continue
            if ctype == "text/plain":
                plain_parts.append(_part_text(part))
            elif ctype == "text/html":
                html_parts.append(_part_text(part))
    elif msg.get_content_type() == "text/html":
        html_parts.append(_part_text(msg))
    else:
        plain_parts.append(_part_text(msg))

    if any(plain_parts):
        body = "\n".join(p for p in plain_parts if p).strip()
    elif any(html_parts):
        body = _html_to_text("\n".join(html_parts))
    else:
        body = ""
    return body, attachments


# ---------------------------------------------------------------------------
# Connessioni IMAP / SMTP
# ---------------------------------------------------------------------------

def _imap_login() -> imaplib.IMAP4_SSL:
    conn = imaplib.IMAP4_SSL(CFG.imap_host)
    conn.login(CFG.address, CFG.app_password)
    return conn


def _safe_logout(conn: imaplib.IMAP4_SSL | None) -> None:
    if conn is None:
        return
    try:
        conn.logout()
    except Exception:
        pass


def _select_inbox(conn: imaplib.IMAP4_SSL, readonly: bool = True) -> None:
    typ, _ = conn.select("INBOX", readonly=readonly)
    if typ != "OK":
        raise RuntimeError("Impossibile selezionare INBOX")


def _find_drafts_folder(conn: imaplib.IMAP4_SSL) -> str:
    """Trova la cartella Bozze via SPECIAL-USE (\\Drafts), in qualunque lingua."""
    typ, data = conn.list()
    if typ == "OK" and data:
        for raw in data:
            line = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
            if "\\Drafts" in line:
                name = _last_list_token(line)
                if name:
                    return name
    return "[Gmail]/Drafts"  # fallback ragionevole per Gmail


def _search_new(conn: imaplib.IMAP4_SSL) -> list[str]:
    """UID delle email in INBOX senza l'etichetta 'Hermes/Processed' (via Gmail X-GM-RAW)."""
    query = f'in:inbox -label:{PROCESSED_LABEL} newer_than:{CFG.search_window}'
    typ, data = conn.uid("SEARCH", "X-GM-RAW", '"' + query + '"')
    if typ != "OK":
        raise RuntimeError(f"Ricerca IMAP fallita: {data}")
    ids = data[0].split() if data and data[0] else []
    return [i.decode() if isinstance(i, bytes) else str(i) for i in ids]


def _fetch_full(conn: imaplib.IMAP4_SSL, uid: str) -> email.message.Message | None:
    """Scarica il messaggio completo SENZA marcarlo come letto (BODY.PEEK)."""
    typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
    if typ != "OK" or not data or not isinstance(data[0], tuple):
        return None
    return email.message_from_bytes(data[0][1])


def _fetch_headers(conn: imaplib.IMAP4_SSL, uid: str) -> email.message.Message | None:
    typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[HEADER])")
    if typ != "OK" or not data or not isinstance(data[0], tuple):
        return None
    return email.message_from_bytes(data[0][1])


def _smtp_send(msg: EmailMessage) -> None:
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL(CFG.smtp_host, CFG.smtp_port, context=context) as smtp:
        smtp.login(CFG.address, CFG.app_password)
        smtp.send_message(msg)


def _build_message(conn: imaplib.IMAP4_SSL, to: str, subject: str, body: str,
                   in_reply_to_uid: str | None) -> EmailMessage:
    """Costruisce un EmailMessage; se è una risposta imposta le intestazioni di thread."""
    msg = EmailMessage()
    msg["From"] = CFG.address
    msg["To"] = to
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = email.utils.make_msgid(domain=CFG.address.split("@")[-1])

    final_subject = subject or ""
    if in_reply_to_uid:
        _select_inbox(conn, readonly=True)
        orig = _fetch_headers(conn, str(in_reply_to_uid))
        if orig is not None:
            orig_id = orig.get("Message-ID")
            if orig_id:
                msg["In-Reply-To"] = orig_id
                refs = orig.get("References")
                msg["References"] = f"{refs} {orig_id}" if refs else orig_id
            if not final_subject:
                final_subject = _decode(orig.get("Subject"))
            if final_subject and not final_subject.lower().startswith("re:"):
                final_subject = "Re: " + final_subject

    msg["Subject"] = final_subject or "(nessun oggetto)"
    msg.set_content(body, subtype="plain", charset="utf-8")
    return msg


# ---------------------------------------------------------------------------
# Server MCP e strumenti
# ---------------------------------------------------------------------------

from mcp.server.fastmcp import FastMCP  # noqa: E402  (import dopo gli helper)

mcp = FastMCP("gmail")


@mcp.tool()
def list_new_emails(max_results: int = 30) -> list[dict] | dict:
    """Elenca le email in arrivo NON ancora gestite (senza etichetta 'Hermes/Processed').

    Restituisce una lista di dict {uid, from, subject, date, snippet}, dalla più recente.
    max_results limita quante email restituire (default 30).
    """
    conn = None
    try:
        conn = _imap_login()
        _select_inbox(conn, readonly=True)
        uids = _search_new(conn)
        uids = uids[-max_results:]
        uids.reverse()
        result = []
        for uid in uids:
            msg = _fetch_full(conn, uid)
            if msg is None:
                continue
            body, _ = _body_and_attachments(msg)
            snippet = _WS_RE.sub(" ", body.replace("\n", " ")).strip()[:200]
            result.append({
                "uid": uid,
                "from": _decode(msg.get("From")),
                "subject": _decode(msg.get("Subject")),
                "date": _decode(msg.get("Date")),
                "snippet": snippet,
            })
        return result
    except Exception as exc:
        return {"error": _err(exc)}
    finally:
        _safe_logout(conn)


@mcp.tool()
def get_email(uid: str) -> dict:
    """Legge il contenuto completo di una email dato il suo uid.

    Restituisce {uid, from, to, date, subject, body_text, attachments}.
    Non marca l'email come letta.
    """
    conn = None
    try:
        conn = _imap_login()
        _select_inbox(conn, readonly=True)
        msg = _fetch_full(conn, str(uid))
        if msg is None:
            return {"error": f"Email uid {uid} non trovata"}
        body, attachments = _body_and_attachments(msg)
        return {
            "uid": str(uid),
            "from": _decode(msg.get("From")),
            "to": _decode(msg.get("To")),
            "date": _decode(msg.get("Date")),
            "subject": _decode(msg.get("Subject")),
            "body_text": body,
            "attachments": attachments,
        }
    except Exception as exc:
        return {"error": _err(exc)}
    finally:
        _safe_logout(conn)


@mcp.tool()
def list_labels() -> list[str] | dict:
    """Elenca le etichette/cartelle Gmail disponibili sull'account."""
    conn = None
    try:
        conn = _imap_login()
        typ, data = conn.list()
        if typ != "OK" or not data:
            return {"error": "LIST fallita"}
        labels = []
        for raw in data:
            line = raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
            name = _last_list_token(line)
            if name:
                labels.append(name)
        return labels
    except Exception as exc:
        return {"error": _err(exc)}
    finally:
        _safe_logout(conn)


def _store_label(uid: str, label: str, add: bool) -> str:
    conn = None
    op = "+X-GM-LABELS" if add else "-X-GM-LABELS"
    try:
        conn = _imap_login()
        _select_inbox(conn, readonly=False)
        typ, data = conn.uid("STORE", str(uid), op, _quote_label(label))
        if typ != "OK":
            return f"ERRORE: impossibile aggiornare l'etichetta ({data})"
        verb = "applicata" if add else "rimossa"
        return f"OK: etichetta '{label}' {verb} alla email uid {uid}"
    except Exception as exc:
        return f"ERRORE: {_err(exc)}"
    finally:
        _safe_logout(conn)


@mcp.tool()
def apply_label(uid: str, label: str) -> str:
    """Applica un'etichetta Gmail a una email SENZA spostarla. Gmail crea l'etichetta se non esiste."""
    return _store_label(uid, label, add=True)


@mcp.tool()
def remove_label(uid: str, label: str) -> str:
    """Rimuove un'etichetta Gmail da una email."""
    return _store_label(uid, label, add=False)


@mcp.tool()
def mark_processed(uid: str) -> str:
    """Segna una email come già gestita applicando l'etichetta 'Hermes/Processed'."""
    return _store_label(uid, PROCESSED_LABEL, add=True)


@mcp.tool()
def create_draft(to: str, subject: str, body: str, in_reply_to_uid: str | None = None) -> str:
    """Crea una BOZZA di email nella cartella Bozze di Gmail (NON la invia).

    Se in_reply_to_uid è indicato, imposta le intestazioni di risposta per restare nel thread.
    """
    conn = None
    try:
        conn = _imap_login()
        msg = _build_message(conn, to, subject, body, in_reply_to_uid)
        drafts = _find_drafts_folder(conn)
        typ, data = conn.append(
            _quote_mailbox(drafts), "(\\Draft)",
            imaplib.Time2Internaldate(time.time()), msg.as_bytes(),
        )
        if typ != "OK":
            return f"ERRORE: impossibile salvare la bozza ({data})"
        return f"OK: bozza salvata in '{drafts}' per {to} — oggetto: {msg['Subject']}"
    except Exception as exc:
        return f"ERRORE: {_err(exc)}"
    finally:
        _safe_logout(conn)


@mcp.tool()
def send_email(to: str, subject: str, body: str, in_reply_to_uid: str | None = None) -> str:
    """INVIA una email tramite SMTP.

    ATTENZIONE: sull'agente di monitoraggio questo strumento va DISABILITATO
    (hermes tools disable <server>:send_email). Esiste solo per il percorso di
    invio approvato manualmente dall'utente.
    """
    conn = None
    try:
        conn = _imap_login()
        msg = _build_message(conn, to, subject, body, in_reply_to_uid)
        _safe_logout(conn)
        conn = None
        _smtp_send(msg)
        return f"OK: email inviata a {to} — oggetto: {msg['Subject']}"
    except Exception as exc:
        return f"ERRORE: {_err(exc)}"
    finally:
        _safe_logout(conn)


# ---------------------------------------------------------------------------
# Selftest da riga di comando + avvio server MCP
# ---------------------------------------------------------------------------

def _selftest() -> int:
    try:
        CFG.validate()
    except Exception as exc:
        print(f"[FAIL] Config: {exc}")
        return 2

    print(f"Account        : {CFG.address}")
    print(f"IMAP host      : {CFG.imap_host}")
    print(f"SMTP host:port : {CFG.smtp_host}:{CFG.smtp_port}")

    conn = None
    try:
        conn = _imap_login()
        print("[OK] Login IMAP riuscito")
        drafts = _find_drafts_folder(conn)
        print(f"Cartella Bozze : {drafts}")
        _select_inbox(conn, readonly=True)
        new_ids = _search_new(conn)
        print(f"Email nuove (senza 'Hermes/Processed'): {len(new_ids)}")
        typ, data = conn.list()
        print(f"Etichette/cartelle totali: {len(data) if typ == 'OK' and data else 0}")
    except Exception as exc:
        print(f"[FAIL] IMAP: {_err(exc)}")
        return 1
    finally:
        _safe_logout(conn)

    try:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(CFG.smtp_host, CFG.smtp_port, context=context) as smtp:
            smtp.login(CFG.address, CFG.app_password)
        print("[OK] Login SMTP riuscito")
    except Exception as exc:
        print(f"[FAIL] SMTP: {_err(exc)}")
        return 1

    print("\n[SUCCESSO] Il connettore può leggere e inviare per questo account.")
    return 0


def main() -> None:
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    CFG.validate()
    mcp.run()


if __name__ == "__main__":
    main()
