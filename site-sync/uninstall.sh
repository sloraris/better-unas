#!/bin/sh
# Remove site-sync's timer, cron line and key line so nothing runs or self-heals.
# Keeps this folder (config, state, the key and Unison's records) unless you pass --purge.
exec python3 "$(dirname "$0")/site_sync.py" uninstall "$@"
