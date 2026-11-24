#!/bin/sh
# The Supervisor starts an add-on with no arguments: that is the dashboard, its files in the add-on's /config.
if [ "$#" -eq 0 ] && [ -n "${SUPERVISOR_TOKEN:-}" ]; then
    exec freesbee-builder dashboard /config --host 0.0.0.0 --port 8099 --data-dir /data
fi
exec freesbee-builder "$@"
