#!/usr/bin/env bash

[ "$REDIRECT" = "true" ] && exit

. ~www-data/cgi/m365.cgi

export M365_GRAPH_TOKEN="$(m365 util accesstoken get --resource https://graph.microsoft.com --output text 2>/dev/null)"

${0%.*}.py "$@"
