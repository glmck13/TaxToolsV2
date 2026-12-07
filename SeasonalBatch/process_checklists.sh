#!/usr/bin/env bash

[ "$REDIRECT" = "true" ] && exit

. ~www-data/cgi/qbo.cgi

export GRAPH_TOKEN="$(m365 util accesstoken get --resource https://graph.microsoft.com --output text 2>/dev/null)"

export DOCUMENT_ROOT="."
export CHECKLIST_SCRIPT="$DOCUMENT_ROOT/process_checklists.py"
export SITE_DOMAIN="tarrantadvisors.sharepoint.com"
export SITE_NAME="/sites/TarrantAdvisorsShare"
export SITE_URL="https://${SITE_DOMAIN}${SITE_NAME}"
#SITE_ID=$(curl -s -H "Authorization: Bearer $GRAPH_TOKEN" "https://graph.microsoft.com/v1.0/sites/${SITE_DOMAIN}:${SITE_NAME}" | jq -r '.id')
#DRIVE_ID=$(curl -s -H "Authorization: Bearer $GRAPH_TOKEN" "https://graph.microsoft.com/v1.0/sites/${SITE_ID}/drives" | jq -r '.value[] | "\(.name): \(.id)"')

exec python3 "$CHECKLIST_SCRIPT" "$@"
