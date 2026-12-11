#!/usr/bin/env bash
# Return to the code that ran before the last deploy (recorded by deploy.sh in .deploy/previous).
# The database is left as it is: new tables from the newer migrations are ignored by the older
# code. To restore a backup as well, see the command deploy.sh printed (backups in /root/gold-backups).
#
#   cd /opt/gold && bash scripts/server/rollback.sh
set -euo pipefail

# The repository: where this script sits, or GOLD_DIR (default /opt/gold) when it was copied out.
here="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$here/../../docker-compose.yml" ]; then cd "$here/../.."; else cd "${GOLD_DIR:-/opt/gold}"; fi
[ -f docker-compose.yml ] || { echo "!! not in the platform folder (set GOLD_DIR)" >&2; exit 1; }
[ -f .deploy/previous ] || { echo "!! no .deploy/previous: nothing recorded to roll back to" >&2; exit 1; }
PREV=$(cat .deploy/previous)
if podman compose version >/dev/null 2>&1; then DC="podman compose"; else DC="docker compose"; fi

echo "current: $(git log -1 --format='%h %s')"
echo "back to: $(git log -1 --format='%h %s' "$PREV")"
read -r -p "Roll back now? [y/N] " answer
answer=${answer//[$'\r\t ']/}  # web terminals send "y\r"
[[ "$answer" =~ ^[Yy]([Ee][Ss])?$ ]] || { echo "cancelled"; exit 1; }
git checkout --quiet --detach "$PREV"
$DC up -d --build --remove-orphans
$DC ps
echo "rolled back to $(git log -1 --format=%h) $(date '+%F %T')" > .deploy/current
