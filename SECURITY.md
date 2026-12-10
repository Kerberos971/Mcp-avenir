# Sécurité — points de vigilance et comparatif de versions

Audit réalisé le 2026-12-10 contre la base **OSV** (api.osv.dev) + `pip-audit`
sur l'environnement résolu (`python:3.12-slim` + `requirements.txt`).

**Résultat de `pip-audit` sur l'ensemble installé : aucune vulnérabilité connue.**
Le comparatif ci-dessous retrace les failles historiques par niveau de version,
pour justifier les choix de versions et les zones à surveiller.

## 1. Comparatif versions / failles (source OSV, écosystème PyPI)

| Paquet (version installée) | Failles connues | Versions corrigées marquantes | Niveau de vigilance |
|---|---|---|---|
| `mcp` 1.30.0 (pin `>=1.30,<2`) | 17 avis. **GHSA-84m7** : accumulation illimitée de sessions sur le transport streamable HTTP → DoS. **GHSA-5h93** : le client HTTP suivait les redirections cross-origin. **GHSA-9h52** : pas de protection DNS-rebinding par défaut. GHSA-3qhf (DoS FastMCP). | 1.30.0 (sessions, redirects), 1.23.0 (DNS rebinding), 1.9.4 (DoS FastMCP) | **Élevé** : c'est le cœur exposé. Le pin `>=1.30,<2` est obligatoire ; surveiller les avis 2.x si migration un jour. |
| `starlette` 1.10.0 | 20 avis, surtout des DoS (multipart, Range header, `request.form()`) et GHSA-86qp (validation du header Host / path poisoning). | 0.25.0, 0.40.0, 0.47.2, 0.49.1, 1.0.1, 1.3.1 | Moyen : on n'expose que `/mcp`, `/admin`, `/api` (pas de `form()` ni de fichiers). |
| `pypdf` 7.3.1 | **119 avis**, majoritairement boucles infinies / consommation RAM sur PDF forgés (signets, tables xref circulaires, XMP). | 6.6.2, 6.7.2, 6.10.0, 6.12.0, 6.16.1, 6.20.0… jusqu'à 7.3.1 | **Élevé** : on parse des pièces jointes **non fiables** (e-mails entrants). Version à jour + limite de taille/timeout côté IMAP. |
| `lxml` 6.2.1 (dep. caldav) | 14 avis : XSS via cleaner HTML, **XXE** (GHSA-vfmq) sur `iterparse`. | 4.6.x, 6.1.0 | Moyen : XXE corrigé en 6.1.0, version courante OK. |
| `python-docx` 1.2.0 / `openpyxl` 3.1.5 | XXE (GHSA-34wj, GHSA-chqf). | 0.8.6 / 2.4.x | Moyen : mêmes entrées non fiables (DOCX/XLSX joints). |
| `uvicorn` 0.56.0 | 4 avis anciens (response splitting, log injection). | 0.11.7 | Faible. |
| `httpx` 0.29.0 / `anyio` 4.16.0 / `idna` 3.21 / `certifi` 2026.11.20 | httpx : validation d'entrée (0.23.0). anyio : spoofing de certificat TLS via IDNA 2003 (GHSA-82r6). idna : DoS (3.7, 3.15). certifi : retrait de racines compromises (emSign, 2026.10.18). | versions courantes toutes au-dessus des correctifs | Faible si on laisse résoudre les dernières versions. |
| `caldav` 3.7.0 / `beautifulsoup4` 4.15.0 | 0 avis | — | Faible. |

## 2. Points de vigilance architecture

- **Tokens par utilisateur** : chaque user Le Chat a son propre Bearer (table `users`), avec partage de comptes (`account_shares`). Seul le super-admin (`MCP_TOKEN` du `.env`) voit tous les comptes. Compromis d'un token = révoquer/régénérer ce seul user dans `/admin`, sans toucher aux autres. Ne jamais commiter les tokens (`.env` git-ignoré, vérifié via `git log -p`).
- **Mot de passe admin `ADMIN_PASSWORD`** transmis en en-tête `X-Admin-Password` à chaque appel `/api/*` : acceptable uniquement parce que tout passe en **HTTPS** via le tunnel Cloudflare (TLS 1.2+). Ne jamais exposer le port 8080 directement sur Internet (pas d'ouverture de port côté box).
- **DNS rebinding** : le SDK MCP < 1.23 n'activait pas la protection par défaut (GHSA-9h52). Atténué ici par le Bearer obligatoire sur `/mcp`, mais ne pas ouvrir le port en direct.
- **DoS par accumulation de sessions MCP** (GHSA-84m7, corrigé en 1.30.0) : le pin `mcp>=1.30,<2` est impératif ; Cloudflare ajoute une couche de filtrage en amont.
- **Pièces jointes non fiables** : PDF/DOCX/XLSX/CSV parsés avec pypdf/python-docx/openpyxl. Failles historiques = boucles infinies / RAM. Vigilance : plafonner la taille lue (`max_chars` existe côté texte ; prévoir un plafond de taille de pièce jointe côté `imap.uid("fetch")` — timeout à surveiller sur les grosses pièces).
- **Base SQLite dans `/data`** : contient les mots de passe des comptes mail en clair. Le volume Docker `mcp-data` doit rester privé (accès Synology restreint), et les sauvegardes chiffrées.
- **Logs** : uvicorn loggue les requêtes (pas les secrets si on ne les loggue pas — le code ne loggue pas les tokens).
- **Page `/admin`** : pas de cookie de session, le mot de passe transite en en-tête à chaque requête. Pas de CSRF possible cross-origin sur `/api` (en-tête custom non préflight-autorisé), mais ne pas introduire de cookie sans `SameSite`.
- **Mises à jour** : relancer `pip-audit` (ou `docker build` + scan) à chaque bump de dépendances ; les avis OSV ci-dessus sont des instantanés.

## 3. Signaler une faille

Ouvrir une issue privée sur ce dépôt (Security advisory) avec la version concernée et le vecteur.
