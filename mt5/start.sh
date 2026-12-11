#!/bin/bash
# Starts MetaTrader 5 under Wine and the RPyC bridge (port 8001) that app.mt5_bridge talks to.
# Run by the desktop session (/defaults/autostart) at every container start. Idempotent: what
# is already in the /config volume (prefix, terminal, Python, packages) is kept.
# Based on gmag11/MetaTrader5-Docker's start.sh (MIT); see the Dockerfile for what changed.
set -u
export WINEPREFIX=/config/.wine WINEDEBUG=-all
W=wine
mt5file="$WINEPREFIX/drive_c/Program Files/MetaTrader 5/terminal64.exe"
mt5setup_url="https://download.mql5.com/cdn/web/metaquotes.software.corp/mt5/mt5setup.exe"
# 64-bit: the terminal is 64-bit, and a 32-bit Python never reaches it ("No IPC connection").
python_url="https://www.python.org/ftp/python/3.9.13/python-3.9.13-amd64.exe"
python_md5="e7062b85c3624af82079794729618eca"  # as published on python.org
port=8001

log() { echo "[mt5] $*"; }

# 0. The web UI (KasmVNC) has no login when PASSWORD is empty, and the logged-in terminal behind
#    it can trade: refuse to start the terminal and the bridge without one (MT5_WEB_PASSWORD).
if [ -z "${PASSWORD:-}" ]; then
    log "MT5_WEB_PASSWORD is empty: set it in .env (the web UI would have no login). Not starting."
    exit 1
fi
# The bridge's shared secret (M1-T17): its clients (live, execution) send it before any call.
if [ "${#MT5_BRIDGE_TOKEN}" -lt 24 ]; then
    log "MT5_BRIDGE_TOKEN is missing or shorter than 24 characters: set it in .env. Not starting."
    exit 1
fi

# 1. Prefix: Windows 11, and no crash debugger — MT5 takes a running debugger for an attack
#    ("A debugger has been found running in your system") and refuses to start.
if [ ! -d "$WINEPREFIX/drive_c" ]; then
    log "creating the Wine prefix"
    WINEDLLOVERRIDES="mscoree,mshtml=" wineboot -i >/dev/null 2>&1
fi
for args in \
    'HKCU\Software\Wine|Version|REG_SZ|win11' \
    'HKCU\Software\Wine\WineDbg|ShowCrashDialog|REG_DWORD|0' \
    'HKLM\Software\Microsoft\Windows NT\CurrentVersion\AeDebug|Debugger|REG_SZ|' \
    'HKLM\Software\Microsoft\Windows NT\CurrentVersion\AeDebug|Auto|REG_SZ|0'; do
    IFS='|' read -r key name type data <<< "$args"
    $W reg add "$key" /v "$name" /t "$type" /d "$data" /f >/dev/null 2>&1
done

# 2. The terminal (MetaQuotes' installer), then start it.
if [ ! -e "$mt5file" ]; then
    log "installing MetaTrader 5"
    curl -fsSL -o /tmp/mt5setup.exe "$mt5setup_url" && $W /tmp/mt5setup.exe /auto
    rm -f /tmp/mt5setup.exe
fi
if [ ! -e "$mt5file" ]; then
    log "MetaTrader 5 is not installed: cannot start"
    exit 1
fi
start_terminal() {
    log "starting the terminal"
    $W "$mt5file" ${MT5_CMD_OPTIONS:-} &
}
terminal_running() { pgrep -f 'terminal64\.exe' >/dev/null; }
terminal_running || start_terminal

# 3. 64-bit Python in Wine (a 32-bit one from an older image is set aside, not deleted).
if ! $W python -c "import struct, sys; sys.exit(struct.calcsize('P') != 8)" >/dev/null 2>&1; then
    log "installing 64-bit Python 3.9.13 in Wine"
    old="$WINEPREFIX/drive_c/Program Files (x86)/Python39-32"
    [ -d "$old" ] && mv "$old" "$old.disabled"
    curl -fsSL -o /tmp/python-amd64.exe "$python_url" \
        && echo "$python_md5  /tmp/python-amd64.exe" | md5sum -c - \
        && $W /tmp/python-amd64.exe /quiet InstallAllUsers=1 PrependPath=1 Include_test=0 Include_launcher=0
    rm -f /tmp/python-amd64.exe
fi

# 4. Windows-side packages, the bridge pinned to the platform's rpyc (app.mt5_bridge).
#    The MetaTrader5 version is checked too: a prefix from an older image kept 5.0.36, whose
#    initialize() hung against the current terminal and froze the whole bridge (2026-12-11).
if ! $W python -c "import MetaTrader5, rpyc, sys; v = tuple(int(x) for x in MetaTrader5.__version__.split('.')[:3]); sys.exit(rpyc.__version__ != (5, 0, 1) or v < (5, 0, 45))" >/dev/null 2>&1; then
    log "installing the Windows-side packages"
    $W python -m pip install -q --no-cache-dir -U "MetaTrader5>=5.0.45" "rpyc==5.0.1"
fi

# 5. The bridge (bridge_server.py, M1-T17): the token first, then only the MetaTrader5
#    functions it allows. It replaced mt5linux's classic server, which ran any Python sent to it.
#    Wine passes MT5_BRIDGE_TOKEN on to the Windows Python. The port is never published.
bridge_listening() { ss -tln | grep -q ":$port\b"; }
start_bridge() {
    log "starting the bridge on port $port"
    $W python 'Z:\Metatrader\bridge_server.py' --port "$port" >>/config/bridge.log 2>&1 &
}
bridge_listening || start_bridge

# 6. Answer the dialogs that would hold the terminal (updates, the first-run account wizard,
#    Wine's Mono prompt) every minute, in the background.
(
    while true; do
        sleep 60
        $W python 'Z:\Metatrader\dismiss_dialogs.py' 2>/dev/null
    done
) &

# 7. Supervision (R4): a terminal or bridge that dies is started again, instead of leaving a
#    container that looks up while prices and orders have stopped. Checked by process and port,
#    not by waiting on them: the terminal restarts itself after an update, and a second copy
#    would be refused anyway. A bridge that listens but no longer answers is what the
#    healthcheck (healthcheck.py) reports.
(
    sleep 90  # the first start (Wine Python, the bridge's server) can take a minute
    misses=0
    while true; do
        terminal_running || start_terminal
        if bridge_listening; then
            misses=0
        else
            misses=$((misses + 1))
            if [ "$misses" -ge 2 ]; then  # twice in a row: not a restart already under way
                log "bridge not listening on $port"
                start_bridge
                misses=0
                sleep 60
            fi
        fi
        sleep 15
    done
) &
