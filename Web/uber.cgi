#!/bin/bash

[ "$VIRTUAL_ENV" ] || source /var/www/webenv/bin/activate

if [ -x ${0%.*}.sh ]; then REDIRECT="true" ${0%.*}.sh
elif [ -x ${0%.*}.py ]; then REDIRECT="true" ${0%.*}.py
fi
