#!/usr/bin/env bash
# Set (or remove) one setting in the platform's .env, safely:
#   - a timestamped backup of .env first (/root/env-backups)
#   - a secret is typed at a hidden prompt (never on the command line, in history or on screen)
#   - written as KEY='value', which compose and the app take literally ($, #, spaces are fine)
#   - prints only the key and the value's length
#
#   bash scripts/server/setenv.sh AI_API_KEY                         # asks, hidden
#   bash scripts/server/setenv.sh AI_MODEL_FAST gemini-flash-lite-latest
#   bash scripts/server/setenv.sh --unset MT5_PASSWORD
#
# Run one secret per command and type it by hand: pasting several commands at once feeds the
# next pasted line to the hidden prompt.
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
if [ -f "$here/../../docker-compose.yml" ]; then cd "$here/../.."; else cd "${GOLD_DIR:-/opt/gold}"; fi
die() { printf '!! %s\n' "$1" >&2; exit 1; }
[ -f .env ] || die "no .env in $(pwd)"

mode=set
if [ "${1:-}" = "--unset" ]; then mode=unset; shift; fi
KEY=${1:-}
[[ "$KEY" =~ ^[A-Z][A-Z0-9_]*$ ]] || die "usage: setenv.sh [--unset] KEY [value]"

mkdir -p /root/env-backups 2>/dev/null && cp .env "/root/env-backups/env-$(date +%F-%H%M%S)" \
  || cp .env .env.bak

if [ "$mode" = unset ]; then
  K="$KEY" python3 -c "
import os; k=os.environ['K']; f='.env'
lines=[l for l in open(f).read().splitlines() if not l.startswith(k + '=')]
open(f, 'w').write('\n'.join(lines) + '\n')"
  echo "$KEY removed"
  exit 0
fi

if [ $# -ge 2 ]; then
  VALUE=$2
else
  read -rs -p "$KEY: " VALUE
  echo
fi
[ -n "$VALUE" ] || die "empty value: nothing written"
case "$VALUE" in *\'*) die "the value contains a single quote ('): not supported" ;; esac

K="$KEY" V="$VALUE" python3 -c "
import os; k=os.environ['K']; v=os.environ['V']; f='.env'
lines=[l for l in open(f).read().splitlines() if not l.startswith(k + '=')]
open(f, 'w').write('\n'.join(lines + [k + \"='\" + v + \"'\"]) + '\n')"
echo "$KEY set (${#VALUE} characters)"
