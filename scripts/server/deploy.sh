#!/usr/bin/env bash
# Deploy a branch from GitHub to this server, safely:
#   1. checks before touching anything (clean code, required .env settings, disk)
#   2. shows what will change (commits, new database migrations) and asks to continue
#   3. backs up the database
#   4. builds the new images while the old containers keep running
#   5. switches over (migrations run first; api waits for them)
#   6. checks health for up to 3 minutes; on failure returns to the previous code by itself
#
#   cd /opt/gold && bash scripts/server/deploy.sh feat/agents-committee      # or main
#   bash scripts/server/deploy.sh <branch> --yes                             # no question
#
# Rollback by hand later: bash scripts/server/rollback.sh
set -euo pipefail

# The repository: where this script sits, or GOLD_DIR (default /opt/gold) when it was copied out.
here="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$here/../../docker-compose.yml" ]; then cd "$here/../.."; else cd "${GOLD_DIR:-/opt/gold}"; fi
[ -f docker-compose.yml ] || { echo "!! not in the platform folder (set GOLD_DIR)" >&2; exit 1; }
ROOT=$(pwd)
REF=${1:-}
YES=${2:-}
BACKUPS=/root/gold-backups
STATE=$ROOT/.deploy
WAIT_SECONDS=180

die() { printf '\n!! %s\n' "$1" >&2; exit 1; }
step() { printf '\n== %s ==\n' "$1"; }
envval() {
  grep -E "^[[:space:]]*$1=" .env | tail -n 1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'
}

[ -n "$REF" ] || die "usage: bash scripts/server/deploy.sh <branch> [--yes]"
if podman compose version >/dev/null 2>&1; then DC="podman compose"
elif docker compose version >/dev/null 2>&1; then DC="docker compose"
else die "no 'podman compose' or 'docker compose' found"; fi

# --- 1. checks ---------------------------------------------------------------------------------
step "Checks"
[ -f .env ] || die ".env is missing (see docs/deploy-inmotion.md, step 4)"
[ -z "$(git status --porcelain --untracked-files=no)" ] || {
  git status --short --untracked-files=no
  die "local changes to tracked files: commit them to GitHub or undo them (git checkout -- <file>) first"
}
secret=$(envval SECRET_KEY || true)
[ "${#secret}" -ge 32 ] || die "SECRET_KEY must be at least 32 characters: python3 -c \"import secrets; print(secrets.token_urlsafe(48))\""
[ "$(envval APP_ENV || true)" = "production" ] || echo "warning: APP_ENV is not 'production'"
profiles=$(envval COMPOSE_PROFILES || true)
if [[ "$profiles" == *mt5* ]]; then
  token=$(envval MT5_BRIDGE_TOKEN || true)
  [ "${#token}" -ge 24 ] || die "COMPOSE_PROFILES has mt5, so MT5_BRIDGE_TOKEN (24+ characters) is required: python3 -c \"import secrets; print(secrets.token_urlsafe(32))\""
fi
[ -n "$(envval AGENT_JUDGE_API_KEY || true)$(envval AGENTS_API_KEY || true)" ] \
  || echo "note: no Gemini key for the agents committee: it stays off (optional)"
free_kb=$(df -Pk "$ROOT" | awk 'NR==2 {print $4}')
[ "$free_kb" -gt 5000000 ] || die "less than 5 GB free disk space"
echo "ok"

# --- 2. what will change -----------------------------------------------------------------------
step "What will change"
git fetch --quiet origin
git rev-parse --verify --quiet "origin/$REF" >/dev/null || die "origin/$REF does not exist on GitHub"
PREV=$(git rev-parse HEAD)
NEXT=$(git rev-parse "origin/$REF")
[ "$PREV" != "$NEXT" ] || { echo "already on origin/$REF ($(git log -1 --format=%h))"; exit 0; }
echo "from: $(git log -1 --format='%h %ad %s' --date=short "$PREV")"
echo "to:   $(git log -1 --format='%h %ad %s' --date=short "$NEXT")"
echo "commits: $(git rev-list --count "$PREV..$NEXT") new"
git log --oneline -n 15 "$PREV..$NEXT"  # -n, not | head: with pipefail a closed pipe stops the script
migrations=$(git diff --name-only --diff-filter=A "$PREV" "$NEXT" -- backend/alembic/versions | grep -E '/[0-9]{4}_' || true)
if [ -n "$migrations" ]; then
  echo "new database migrations (applied automatically):"
  echo "$migrations" | sed 's/^/  /'
fi
if [ "$YES" != "--yes" ]; then
  read -r -p "Deploy origin/$REF now? [y/N] " answer
  answer=${answer//[$'\r\t ']/}  # web terminals send "y\r"
  [[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]] || die "cancelled"
fi

# --- 3. backup ---------------------------------------------------------------------------------
step "Database backup"
mkdir -p "$BACKUPS" "$STATE"
stamp=$(date +%Y%m%d-%H%M%S)
backup="$BACKUPS/gold-$stamp-$(git rev-parse --short "$PREV").sql.gz"
PGUSER=$(envval POSTGRES_USER || true); PGUSER=${PGUSER:-gold}
PGDB=$(envval POSTGRES_DB || true); PGDB=${PGDB:-gold}
$DC exec -T db pg_dump -U "$PGUSER" "$PGDB" | gzip > "$backup"
[ "$(stat -c %s "$backup")" -gt 10000 ] || die "the backup looks empty: $backup"
header=$(gunzip -c "$backup" 2>/dev/null | head -n 5 || true)
grep -q "PostgreSQL database dump" <<<"$header" || die "the backup does not start like a pg_dump file: $backup"
echo "saved $backup ($(du -h "$backup" | cut -f1))"
ls -1t "$BACKUPS"/gold-*.sql.gz | tail -n +11 | xargs -r rm -f  # keep the last 10
echo "$PREV" > "$STATE/previous"

# --- 4. build while the old version keeps running -----------------------------------------------
step "Build"
git checkout --quiet --detach "$NEXT"
if ! $DC build; then
  git checkout --quiet --detach "$PREV"
  die "build failed; the code is back on $(git log -1 --format=%h) and the running containers were not touched"
fi

# --- 5. switch over ----------------------------------------------------------------------------
step "Switch over"
# The MT5 network is external (docker-compose.yml): create it once, without DNS under podman.
# Always, not only with the mt5 profile: nginx joins it (the terminal's web desktop for admins).
if podman --version >/dev/null 2>&1; then
  podman network exists gold-platform_mt5net \
    || podman network create --disable-dns --subnet 10.250.77.0/24 gold-platform_mt5net
else
  docker network inspect gold-platform_mt5net >/dev/null 2>&1 \
    || docker network create --subnet 10.250.77.0/24 gold-platform_mt5net
fi
rollback() {
  echo "!! $1 — returning to $(git log -1 --format='%h' "$PREV")" >&2
  git checkout --quiet --detach "$PREV"
  $DC up -d --build --remove-orphans || true
  echo "rolled back. New tables added by the new migrations stay in the database; the old code" >&2
  echo "ignores them. To restore the database itself (TimescaleDB), see docs/deploy-inmotion.md" >&2
  echo "step 10 \"restore a backup\"; this backup: $backup" >&2
  exit 1
}
$DC up -d --remove-orphans || rollback "starting the containers failed (see: $DC logs migrate)"
# nginx's config and the frontend are bind mounts: compose does not recreate nginx when only
# their files change, and a single-file mount keeps the old file until the container restarts.
$DC restart nginx || rollback "nginx did not restart (see: $DC logs nginx)"

# --- 6. health ---------------------------------------------------------------------------------
step "Health"
PORT=$(envval HTTP_PORT || true); PORT=${PORT:-8080}; PORT=${PORT##*:}
deadline=$((SECONDS + WAIT_SECONDS))
until curl -sf -m 5 "http://127.0.0.1:${PORT}/api/v1/health" >/dev/null; do
  [ $SECONDS -lt $deadline ] || rollback "no healthy answer on 127.0.0.1:${PORT} within ${WAIT_SECONDS}s"
  sleep 5
done
curl -s -m 5 "http://127.0.0.1:${PORT}/api/v1/health"; echo
$DC ps
echo "$REF $(git log -1 --format='%h %ad' --date=short) deployed $(date '+%F %T')" > "$STATE/current"

step "Done"
echo "deployed origin/$REF ($(git log -1 --format=%h)); backup: $backup"
if echo "$migrations" | grep -qE '/001[34]_' && [ -n "$(envval TELEGRAM_BOT_TOKEN || true)" ]; then
  echo "next: re-link Telegram from Settings → Notifications (migrations 0013/0014 changed the link)"
fi
echo "check the site: /status.html, and: $DC logs --tail 50 api engine worker telegram"
