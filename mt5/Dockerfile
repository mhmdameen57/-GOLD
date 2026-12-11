# MetaTrader 5 under Wine, with its MetaTrader5 Python package served over RPyC (port 8001) for
# app.mt5_bridge: live prices and demo execution on a Linux server, no Windows machine.
#
# Built on the LinuxServer KasmVNC base (a virtual screen for the terminal), like
# gmag11/MetaTrader5-Docker (MIT), with the fixes found while deploying it (2026-11-19..23):
#   * Wine 11.10: 10.x and 11.0 make MT5 stop with "A debugger has been found running in your
#     system"; 11.11 has no i386 packages for bookworm yet
#   * DISABLE_IPV6: the server has no IPv6, and the web UI's nginx looped on [::]:3000
#   * the bridge is our bridge_server.py (M1-T17): a token, then only the MetaTrader5 functions
#     it allows. It replaced mt5linux's classic RPyC server, which ran any Python sent to it.
#     rpyc 5.0.1 on both sides, like app.mt5_bridge
# The Windows side (64-bit Python, packages, registry) lives in the /config volume: start.sh.
#
# Never publish 8001 (or 3000): only the platform's `mt5net` network reaches this container
# (docker-compose.yml, service mt5), and the bridge's clients need MT5_BRIDGE_TOKEN.
FROM ghcr.io/linuxserver/baseimage-kasmvnc:debianbookworm

ARG WINE_VERSION=11.10~bookworm-1
ENV TITLE=MetaTrader5 \
    WINEPREFIX=/config/.wine \
    WINEDEBUG=-all \
    DISABLE_IPV6=true

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 python3-pip curl gnupg ca-certificates iproute2 procps \
    && mkdir -pm755 /etc/apt/keyrings \
    && curl -fsSL https://dl.winehq.org/wine-builds/winehq.key \
        | gpg --dearmor -o /etc/apt/keyrings/winehq-archive.key \
    && curl -fsSL -o /etc/apt/sources.list.d/winehq-bookworm.sources \
        https://dl.winehq.org/wine-builds/debian/dists/bookworm/winehq-bookworm.sources \
    && dpkg --add-architecture i386 \
    && apt-get update \
    && apt-get install -y --install-recommends \
        "winehq-devel=${WINE_VERSION}" "wine-devel=${WINE_VERSION}" \
        "wine-devel-amd64=${WINE_VERSION}" "wine-devel-i386:i386=${WINE_VERSION}" \
    && pip3 install --break-system-packages --no-cache-dir "rpyc==5.0.1" \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

COPY start.sh dismiss_dialogs.py healthcheck.py bridge_server.py /Metatrader/
COPY autostart /defaults/autostart
RUN chmod +x /Metatrader/start.sh

EXPOSE 3000 8001
VOLUME /config
