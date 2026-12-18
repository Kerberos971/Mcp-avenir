#!/bin/bash
# Déploiement semi-automatique du serveur MCP sur le NAS (Synology), en SSH.
# Usage :  ssh <nas>  puis  cd /volume1/docker/mcp-avenir && ./deploy.sh
#         ./deploy.sh --rollback   (revient à l'image précédente)
set -euo pipefail

cd "$(dirname "$0")"

if ! command -v docker >/dev/null 2>&1; then
  echo "ERREUR : docker CLI introuvable (Container Manager doit être installé)." >&2
  exit 1
fi

if [ ! -f .env ]; then
  echo "== Premier déploiement : création interactive du .env (rien n'est écrit dans git) =="
  read -rsp "MCP_TOKEN (super-admin, sera aussi le token du connecteur Le Chat) : " MCP_TOKEN; echo
  read -rsp "ADMIN_PASSWORD (page /admin) : " ADMIN_PASSWORD; echo
  read -rsp "CLOUDFLARE_TUNNEL_TOKEN (Zero Trust > Tunnels) : " CF_TOKEN; echo
  read -rsp "MISTRAL_API_KEY (OCR, facultatif, Entrée pour laisser vide) : " MISTRAL_KEY; echo
  cat > .env <<EOF
MCP_TOKEN=$MCP_TOKEN
ADMIN_PASSWORD=$ADMIN_PASSWORD
DATA_DIR=/data
MCP_PORT=8080
MISTRAL_API_KEY=$MISTRAL_KEY
CLOUDFLARE_TUNNEL_TOKEN=$CF_TOKEN
TUNNEL_TOKEN=$CF_TOKEN
EOF
  chmod 600 .env
  echo ".env créé (chmod 600)."
fi

# garde : le token du tunnel est indispensable pour que cloudflared démarre
if ! grep -q '^TUNNEL_TOKEN=..' .env; then
  echo "ERREUR : TUNNEL_TOKEN vide dans .env — récupère le token du tunnel 'nas-aven' dans Cloudflare" >&2
  echo "        (Zero Trust > Tunnels > nas-aven > onglet Docker) et relance." >&2
  exit 1
fi

if [ "${1:-}" = "--rollback" ]; then
  echo "== Rollback sur l'image précédente =="
  PREV=$(docker images --format '{{.ID}} {{.CreatedAt}}' | grep mcp-avenir | awk 'NR==2{print $1}')
  if [ -z "$PREV" ]; then echo "Aucune image précédente trouvée." >&2; exit 1; fi
  docker tag "$PREV" mcp-avenir:latest
else
  echo "== Build de l'image =="
  docker build -t mcp-avenir:latest .
fi

if docker compose version >/dev/null 2>&1; then
  COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE="docker-compose"   # DSM 6.2.4 (Container Manager)
else
  echo "ERREUR : ni 'docker compose' ni 'docker-compose' trouvé." >&2; exit 1
fi

echo "== Démarrage ($COMPOSE) =="
$COMPOSE up -d mcp cloudflared
sleep 5

echo "== Smoke test local (tools/list via /mcp) =="
MCP_TOKEN=$(grep '^MCP_TOKEN=' .env | cut -d= -f2-)
INIT='{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"deploy","version":"1"}}}'
CODE=$(curl -s -o /dev/null -w "%{http_code}" -X POST http://127.0.0.1:8080/mcp \
  -H "Authorization: Bearer $MCP_TOKEN" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" -d "$INIT")
echo "smoke test initialize /mcp -> HTTP $CODE (attendu: 200)"
[ "$CODE" = "200" ] || { echo "ECHEC du smoke test, voir: $COMPOSE logs mcp" >&2; exit 1; }

echo
echo "== Déployé. Admin : https://mcp.vp2m.cloud/admin   MCP : https://mcp.vp2m.cloud/mcp =="
