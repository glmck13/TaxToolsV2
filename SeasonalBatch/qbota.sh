#!/bin/bash

export PATH=:$HOME/bin:$PATH

qboRefresh.sh >/dev/null
. ${HOME}/etc/qboTokens.conf

source /var/www/webenv/bin/activate

exec "${0%.*}.py" "$@"
