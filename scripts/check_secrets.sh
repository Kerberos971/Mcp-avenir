#!/bin/bash
# Échoue si un ajout de l'historique git ressemble à un secret en clair.
# Exclus : placeholders et valeurs de test (test-*, exemple, etc.).
set -uo pipefail
matches=$(git log -p \
  | grep -E '^\+' \
  | grep -iE '(TOKEN|PASSWORD|API_KEY)\s*=\s*"[A-Za-z0-9+/=_-]{16,}"' \
  | grep -viE 'test|exemple|example|placeholder|change-me|votre|xxxx' || true)
if [ -n "$matches" ]; then
  echo "Secret potentiel détecté dans l'historique :" >&2
  echo "$matches" >&2
  exit 1
fi
echo "Aucun secret en clair détecté dans l'historique."
