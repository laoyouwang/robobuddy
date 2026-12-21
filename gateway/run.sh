#!/bin/bash
# RoboBuddy gateway launcher (reads /opt/robobuddy/.env)
set -euo pipefail
APP_DIR=/opt/robobuddy
cd "$APP_DIR"
set -a
# shellcheck disable=SC1091
source "$APP_DIR/.env"
set +a
exec "$APP_DIR/venv/bin/python" "$APP_DIR/app/server.py"
