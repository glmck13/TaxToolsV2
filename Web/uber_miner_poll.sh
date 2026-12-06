#!/usr/bin/env bash

[ "$REDIRECT" = "true" ] && exit

. ~www-data/cgi/m365.cgi

export M365_GRAPH_TOKEN="$(m365 util accesstoken get --resource https://graph.microsoft.com --output text 2>/dev/null)"

export DOCUMENT_ROOT=""
export MINER_SCRIPT="$DOCUMENT_ROOT/cgi/uber_miner.py"
export SP_MOUNT_ROOT="/var/www/SharePoint/Company"
export LOCK_FILE="/var/www/tmp/uber_miner.lock"
export DEFAULT_TAX_YEAR="2026"

export SP_SITE_DOMAIN="tarrantadvisors.sharepoint.com"
export SP_SITE_NAME="/sites/Company"
export SP_SITE_URL="https://${SP_SITE_DOMAIN}${SP_SITE_NAME}"
#SITE_ID=$(curl -s -H "Authorization: Bearer $M365_GRAPH_TOKEN" "https://graph.microsoft.com/v1.0/sites/${SP_SITE_DOMAIN}:${SP_SITE_NAME}" | jq -r '.id')
#SP_DRIVE_ID=$(curl -s -H "Authorization: Bearer $M365_GRAPH_TOKEN" "https://graph.microsoft.com/v1.0/sites/${SITE_ID}/drives" | jq -r '.value[] | "\(.name): \(.id)"')
export SP_DRIVE_ID=""

# Azure Document Intelligence (prebuilt-read OCR)
export AZURE_DOCUMENT_INTELLIGENCE_ENDPOINT="https://tarrantadvisors.cognitiveservices.azure.com/"
export AZURE_DOCUMENT_INTELLIGENCE_KEY=""

# Azure OpenAI (Structured Reconciliation & Nugget Extraction)
export AZURE_OPENAI_ENDPOINT="https://tarrantadvisors.openai.azure.com/"
export AZURE_OPENAI_API_KEY=""
export AZURE_OPENAI_DEPLOYMENT_NAME="gpt-5.4"

# Prevent overlapping daemon runs; exit cleanly (0) if a sweep is already active
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] uber_miner already running; skipping tick."
    exit 0
fi

exec python3 "$MINER_SCRIPT" "$@"
