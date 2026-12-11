#!/usr/bin/env bash
# Read-only report of what runs on the server: code version, containers, health, database
# migration, .env settings (names and whether set — never the values), disk, recent errors.
#
#   cd /opt/gold && bash scripts/server/check.sh
#
# It changes nothing except `git fetch` (to compare with GitHub).
set -uo pipefail

# The repository: where this script sits, or GOLD_DIR (default /opt/gold) when it was copied out.
here="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$here/../../docker-compose.yml" ]; then cd "$here/../.."; else cd "${GOLD_DIR:-/opt/gold}"; fi
[ -f docker-compose.yml ] || { echo "!! not in the platform folder (set GOLD_DIR)" >&2; exit 1; }
ROOT=$(pwd)

if podman compose version >/dev/null 2>&1; then
  DC="podman compose"
elif docker compose version >/dev/null 2>&1; then
  DC="docker compose"
else
  echo "!! no 'podman compose' or 'docker compose' found" >&2
  exit 1
fi

section() { printf '\n== %s ==\n' "$1"; }
envval() { # value of KEY in .env (last one wins), without quotes; empty when unset
  [ -f .env ] || return 0
  grep -E "^[[:space:]]*$1=" .env | tail -n 1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'
}
setflag() { local v; v=$(envval "$1"); if [ -n "$v" ]; then echo "set (${#v} chars)"; else echo "EMPTY"; fi; }

section "Code"
echo "folder:   $ROOT"
echo "branch:   $(git rev-parse --abbrev-ref HEAD 2>/dev/null)"
echo "commit:   $(git log -1 --format='%h %ad %s' --date=short 2>/dev/null)"
if [ -n "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]; then
  echo "!! local changes to tracked files (a deploy would refuse to run):"
  git status --short --untracked-files=no
fi
[ -f .deploy/current ] && echo "last deploy: $(cat .deploy/current)"
git fetch --quiet origin 2>/dev/null && {
  for b in main feat/ui-redesign feat/agents-committee; do
    if git rev-parse --verify --quiet "origin/$b" >/dev/null; then
      behind=$(git rev-list --count "HEAD..origin/$b")
      echo "origin/$b: $(git log -1 --format='%h %ad' --date=short "origin/$b")  (server is $behind commits behind)"
    fi
  done
}

section "Containers"
$DC ps

section "Health"
PORT=$(envval HTTP_PORT); PORT=${PORT:-8080}; PORT=${PORT##*:}
curl -s -m 10 "http://127.0.0.1:${PORT}/api/v1/health" || echo "!! no answer on 127.0.0.1:${PORT}"
echo

section "Database migration"
PGUSER=$(envval POSTGRES_USER); PGUSER=${PGUSER:-gold}
PGDB=$(envval POSTGRES_DB); PGDB=${PGDB:-gold}
applied=$($DC exec -T db psql -U "$PGUSER" -d "$PGDB" -tAc "select version_num from alembic_version" 2>/dev/null)
latest=$(ls backend/alembic/versions/ 2>/dev/null | grep -E '^[0-9]{4}_' | sort | tail -n 1 | cut -c1-4)
echo "applied: ${applied:-unknown}   latest in this code: ${latest:-unknown}"

section ".env (names only)"
echo "APP_ENV:            $(envval APP_ENV)"
echo "COMPOSE_PROFILES:   $(envval COMPOSE_PROFILES)"
echo "HTTP_PORT:          $(envval HTTP_PORT)"
echo "COOKIE_SECURE:      $(envval COOKIE_SECURE)"
for k in SECRET_KEY POSTGRES_PASSWORD MT5_BRIDGE_TOKEN MT5_PASSWORD MT5_TRADING_PASSWORD \
         TELEGRAM_BOT_TOKEN AI_API_KEY ANTHROPIC_API_KEY AGENTS_API_KEY AGENT_REGIME_API_KEY \
         AGENT_NEWS_API_KEY AGENT_SETUP_API_KEY AGENT_RISK_API_KEY AGENT_JUDGE_API_KEY; do
  printf '%-20s %s\n' "$k:" "$(setflag "$k")"
done
echo "AGENTS_MODE:        $(envval AGENTS_MODE)"

section "Disk"
df -h "$ROOT" /var/lib/containers 2>/dev/null | sort -u

section "Errors in the last hour"
for s in api engine worker telegram live; do
  n=$($DC logs --since 1h "$s" 2>/dev/null | grep -ciE 'error|traceback|exception')
  echo "$s: ${n:-0}"
done

section "Backups"
if ls /root/gold-backups/gold-*.sql.gz >/dev/null 2>&1; then ls -lt /root/gold-backups | sed -n "1,4p"; else echo "none in /root/gold-backups"; fi
