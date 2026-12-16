#!/bin/bash

export PATH=:$HOME/bin:$PATH

qboRefresh.sh >/dev/null
. ${HOME}/etc/qboTokens.conf

export TENANT_URL="https://tarrantadvisors.sharepoint.com"
export SITE_URL="${TENANT_URL}/sites/TarrantAdvisorsShare"
export AUTH_TOKEN=$(m365 util accesstoken get --resource "$TENANT_URL" --output text)

source /var/www/webenv/bin/activate

export GEMINI_API_KEY=""

exec "${0%.*}.py" "$@"
