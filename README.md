# Gmail connector per Hermes

Server **MCP (stdio)** che collega **una** casella Gmail via **IMAP/SMTP** usando una
**App Password**. Codice tutto nostro, solo standard library Python + l'SDK MCP ufficiale.
Nessuna credenziale nel codice: si legge tutto da variabili d'ambiente.

Per due account (es. `ivano.palumbo` e `peripac`) si avviano **due istanze** con env diverse.

## Variabili d'ambiente

| Variabile | Obblig. | Default | Note |
|---|---|---|---|
| `GMAIL_ADDRESS` | ✅ | — | es. `nome@gmail.com` |
| `GMAIL_APP_PASSWORD` | ✅ | — | App Password 16 caratteri (spazi ok, vengono tolti) |
| `GMAIL_IMAP_HOST` | ❌ | `imap.gmail.com` | |
| `GMAIL_SMTP_HOST` | ❌ | `smtp.gmail.com` | |
| `GMAIL_SMTP_PORT` | ❌ | `465` | SSL |

## Strumenti esposti (MCP tools)

| Tool | Cosa fa |
|---|---|
| `list_new_emails` | Email in arrivo **senza** l'etichetta `Hermes/Processed` |
| `get_email` | Contenuto completo di una email (non la marca come letta) |
| `list_labels` | Elenca etichette/cartelle |
| `apply_label` | Applica un'etichetta (senza spostare) |
| `remove_label` | Rimuove un'etichetta |
| `mark_processed` | Applica `Hermes/Processed` (deduplica) |
| `create_draft` | Crea una **bozza** in Gmail (cartella Bozze, rilevata via SPECIAL-USE) |
| **`send_email`** | **INVIA** una email — **da disabilitare** sull'agente di monitoraggio |

## Setup

```bash
uv venv --python 3.12
uv pip install --python .venv/bin/python -r requirements.txt
```

## Collaudo (selftest) — non invia nulla

```bash
GMAIL_ADDRESS=nome@gmail.com GMAIL_APP_PASSWORD="xxxx xxxx xxxx xxxx" \
  ./.venv/bin/python gmail_connector.py --selftest
```

Verifica login IMAP+SMTP, rileva la cartella Bozze, conta le email nuove ed elenca le etichette.

## Aggancio a Hermes (profilo `mail`)

Un'istanza per account (le password vanno nelle env del server, non nel codice):

```bash
# Account principale
HERMES_PROFILE=mail hermes mcp add gmail-ivano \
  --command /home/aiops/.hermes/gmail-connector/.venv/bin/python \
  --env GMAIL_ADDRESS=ivano.palumbo@gmail.com GMAIL_APP_PASSWORD=xxxxxxxxxxxxxxxx \
  --args /home/aiops/.hermes/gmail-connector/gmail_connector.py

# Account finanziario
HERMES_PROFILE=mail hermes mcp add gmail-peripac \
  --command /home/aiops/.hermes/gmail-connector/.venv/bin/python \
  --env GMAIL_ADDRESS=peripacpalumbo@gmail.com GMAIL_APP_PASSWORD=yyyyyyyyyyyyyyyy \
  --args /home/aiops/.hermes/gmail-connector/gmail_connector.py
```

## Guardrail: togliere l'invio all'agente di monitoraggio

```bash
HERMES_PROFILE=mail hermes tools disable gmail-ivano:send_email gmail-peripac:send_email
```

Così l'agente può leggere, etichettare e creare bozze, ma **non** inviare. L'invio resta
possibile solo dal percorso di approvazione manuale dell'utente.
