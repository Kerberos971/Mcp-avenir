# Mcp-avenir

Serveur **MCP** (Model Context Protocol) pour les messageries **o2switch** (IMAP/SMTP) et les agendas **CalDAV**, multi-comptes, avec page d'administration web intégrée et **validation humaine obligatoire avant tout envoi d'e-mail**.

## Routes

| Route    | Rôle                                                        | Authentification                  |
|----------|-------------------------------------------------------------|-----------------------------------|
| `/mcp`   | Serveur MCP (streamable HTTP)                               | `Authorization: Bearer <token user>` |
| `/admin` | Page web de gestion (comptes, signatures, envois en attente) | `ADMIN_PASSWORD` (champ de login)  |
| `/api/*` | API JSON utilisée par la page d'admin                       | en-tête `X-Admin-Password`        |

## Outils MCP exposés

- **Lecture** : `list_emails`, `search_emails`, `read_email`, `read_attachment` (PDF, DOCX, XLSX, CSV, texte ; OCR Mistral pour PDF scannés/images si `MISTRAL_API_KEY`), `mark_email`, `list_accounts`
- **Envoi avec confirmation** : `prepare_send` / `prepare_reply` → aperçu + code `CONF-XXXX` + copie dans Brouillons ; `confirm_send(code)` envoie réellement (avec signature et logo) ; `cancel_send(code)` annule ; `list_pending` suit les envois en attente (expiration **48 h**, purge automatique)
- **Agenda CalDAV** : `list_events`, `create_event`, `delete_event`, `find_free_slots`
- **Diagnostic** : `POST /api/accounts/{id}/test` (IMAP 993, SMTP 465, CalDAV) depuis la page d'admin

## Installation locale

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt          # runtime
pip install -r requirements-dev.txt      # tests uniquement
cp .env.example .env                     # puis éditer .env (aucun secret commité)
python server.py                         # écoute sur MCP_PORT (8080 par défaut)
```

Variables d'environnement (voir `.env.example`) : `MCP_TOKEN`, `ADMIN_PASSWORD`, `DATA_DIR`, `MCP_PORT`, `MISTRAL_API_KEY` (facultatif), `CLOUDFLARE_TUNNEL_TOKEN` (compose uniquement).

## Déploiement semi-automatique (NAS en SSH)

```bash
ssh <nas>
cd /volume1/docker
# dépôt PRIVÉ : cloner avec un Personal Access Token read-only (Settings > Developer settings
# > Fine-grained tokens, scope repo Mcp-avenir, permission Contents: Read) :
git clone -b vibe/session1-31902e https://<TOKEN>@github.com/Kerberos971/Mcp-avenir.git
# (ou rendre le dépôt public : aucun secret n'y est commité, scan CI + scripts/check_secrets.sh)
cd mcp-avenir
./deploy.sh                      # crée le .env en interactif au 1er lancement, build, up, smoke test
./deploy.sh --rollback           # revient à l'image précédente
```

## Mises à jour automatisées et testées

- **Dependabot** (`.github/dependabot.yml`, hebdomadaire) ouvre une PR par dépendance ; la **CI** (`.github/workflows/ci.yml`) lance les 35 tests (unitaires + intégration) sur chaque PR et chaque push → seules les mises à jour prouvées passent.
- **Pseudo-serveur o2switch** (`tests/mock_o2switch.py`) : IMAP 993 / SMTP 465 / CalDAV 2080 mockés, utilisés par `tests/test_integration_mock.py` (lecture mail, prepare→confirm avec archivage Brouillons/Envoyés, reply, création d'événement CalDAV). En local : `docker compose --profile test up -d mock`.
- **Staging** : `docker compose --profile staging up -d mcp-staging` (port 8081, volume séparé) pour valider en quasi-réel avant prod.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest tests/ -q     # 35 tests : 31 unitaires + 4 intégration (mock)

Tests unitaires **sans réseau** (IMAP/SMTP/CalDAV mockés) : construction MIME (`multipart/alternative` > `text/plain` + `multipart/related` > `text/html` + `image/png` avec `Content-ID: mcp-logo`), signature texte+HTML, flux `prepare → confirm / cancel / expiration 48 h`, `_parse_date`, `_find_folder`, extraction de pièces jointes, API admin (auth, CRUD comptes, `/api/pending`).

## Déploiement Docker (Synology)

```bash
cp .env.example .env   # renseigner MCP_TOKEN, ADMIN_PASSWORD, CLOUDFLARE_TUNNEL_TOKEN...
docker compose up -d --build
```

- Service `mcp` : image buildée depuis le `Dockerfile`, port 8080, volume `mcp-data` sur `/data` (SQLite persistant).
- Service `cloudflared` : tunnel Cloudflare, **token passé uniquement via la variable d'environnement** `CLOUDFLARE_TUNNEL_TOKEN`.

Sur Synology : Container Manager → Projet → créer depuis ce `docker-compose.yml` (avec le `.env` réel à côté).

### Tunnel Cloudflare

1. Cloudflare Zero Trust → Networks → Tunnels → créer un tunnel, récupérer le **token**.
2. Renseigner `CLOUDFLARE_TUNNEL_TOKEN` dans `.env`.
3. Ajouter une route publique : `mcp.vp2m.cloud` → `http://mcp:8080`.
4. Test public : `POST https://mcp.vp2m.cloud/mcp` avec `Authorization: Bearer $MCP_TOKEN` (JSON-RPC `tools/list`).

## Enregistrement du connecteur dans Le Chat

1. Dans Mistral Le Chat (compte du client et de l'assistante) → Connecteurs → ajouter un connecteur MCP.
2. URL : `https://mcp.vp2m.cloud/mcp` — Auth : Bearer → `MCP_TOKEN`.
3. Parcours de bout en bout : lire un e-mail, préparer une réponse (`prepare_reply` → aperçu + code), **confirmation explicite du client**, `confirm_send`, création d'un événement (`create_event`) visible sur l'iPhone (abonnement CalDAV).

## Points de vigilance o2switch

- **Dossier « Sent »** : cPanel ne copie pas toujours les e-mails envoyés en SMTP ; le serveur fait un `imap.append` best-effort — vérifier le nom réel avec `account_test`.
- **Brouillons** : les brouillons préparés s'accumulent côté cPanel ; les envois en attente sont purgés après 48 h.
- **CalDAV** : URL de la forme `https://<serveur>.o2switch.net:2080`, calendrier par défaut à ajuster (`caldav_calendar`) — `account_test` liste les calendriers disponibles.
- **Grosses pièces jointes** : timeout `imap.uid("fetch")` à surveiller sur les PDF/XLSX volumineux.

## Utilisateurs et partage de comptes

- Chaque utilisateur Le Chat a **son propre Bearer token** (créé dans `/admin` → « Utilisateurs MCP », token affiché une seule fois, régénérable). Le `MCP_TOKEN` du `.env` reste le super-admin (bootstrap).
- Un user ne voit et n'utilise **que les comptes partagés avec lui** (bouton « Partager » sur chaque compte) : `list_accounts`, `list_pending` et le paramètre `account` des outils sont filtrés ; un compte non partagé renvoie une erreur explicite.
- Les envois en attente (`pending_sends`) sont eux aussi filtrés par user.

## Sécurité

Voir [SECURITY.md](SECURITY.md) : comparatif des versions de dépendances et failles connues (OSV), points de vigilance (Bearer `MCP_TOKEN`, pièces jointes non fiables, volume `/data`, tunnel Cloudflare).

## Dépannage

- `401` sur `/mcp` : vérifier `MCP_TOKEN` (Bearer exact).
- `401` sur `/api/*` : la page `/admin` envoie l'en-tête `X-Admin-Password` ; en direct, passer ce même en-tête avec `ADMIN_PASSWORD`.
- Variables manquantes au démarrage : `MCP_TOKEN` et `ADMIN_PASSWORD` sont **requis** (erreur `KeyError` explicite).
- Aucun secret dans le repo : `git log -p` vérifié, seul `.env.example` est commité.
