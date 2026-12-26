#!/bin/bash
# RoboBuddy gateway deploy (rsync local -> server, doc/07 §11.5)
#   usage: ./gateway/deploy.sh            # sync + restart + wait for /health
#          ./gateway/deploy.sh --no-restart
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HOST="${GW_DEPLOY_HOST:-root@150.158.106.241}"
REMOTE="${GW_DEPLOY_DIR:-/opt/robobuddy}"
RESTART=1
[ "${1:-}" = "--no-restart" ] && RESTART=0

echo "==> 1/4 sync app package -> ${HOST}:${REMOTE}/app/"
rsync -az --delete \
  --exclude '__pycache__/' --exclude '*.pyc' --exclude 'tests/' --exclude '.pytest_cache/' \
  "${HERE}/app/" "${HOST}:${REMOTE}/app/"

echo "==> 2/4 sync runtime config -> ${HOST}:${REMOTE}/config/"
ssh "$HOST" "mkdir -p '${REMOTE}/config' '${REMOTE}/data' && chmod 750 '${REMOTE}/config' '${REMOTE}/data'"
rsync -az --delete --exclude '__pycache__/' \
  "${HERE}/app/system_config.json" "${HERE}/app/lexicon_crisis.json" \
  "${HERE}/app/lexicon_crisis_teen.json" "${HERE}/app/lexicon_highrisk.json" \
  "${HOST}:${REMOTE}/config/"

echo "==> 3/4 sync launch scripts + requirements + web static page"
rsync -az "${HERE}/requirements.txt" "${HOST}:${REMOTE}/app/requirements.txt"
if [ -d "${HERE}/web" ]; then
  ssh "$HOST" "mkdir -p '${REMOTE}/web'"
  rsync -az --delete "${HERE}/web/" "${HOST}:${REMOTE}/web/"
  ssh "$HOST" "chown -R root:root '${REMOTE}/web' && chmod -R a+rX '${REMOTE}/web'"
fi
ssh "$HOST" "chmod +x '${REMOTE}/run.sh'"

if [ "$RESTART" = "1" ]; then
  echo "==> 4/4 restart + health check"
  ssh "$HOST" "supervisorctl reread >/dev/null; supervisorctl update >/dev/null 2>&1 || true; supervisorctl restart robobuddy-gateway"
  for i in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    if out=$(ssh "$HOST" "curl -s -m 2 http://127.0.0.1:8787/health" 2>/dev/null) && [ -n "$out" ]; then
      echo "health: $out"
      case "$out" in
        *'"db_ok": true'*|*'"db_ok":true'*)
          echo "OK: gateway up with db_ok=true"
          exit 0;;
      esac
    fi
  done
  echo "WARN: health did not report db_ok=true; recent log:" >&2
  ssh "$HOST" "tail -n 40 '${REMOTE}/logs/gateway.out.log'" >&2 || true
  exit 1
else
  echo "==> skipped restart"
fi
