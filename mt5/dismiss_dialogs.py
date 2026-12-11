"""Answer the MetaTrader 5 dialogs that hold the terminal on a headless server (run under Wine
by start.sh every minute). Each rule: (window title or None, a control text that identifies the
window or None, the button to press)."""

import ctypes
import ctypes.wintypes as w

u = ctypes.windll.user32
EnumProc = ctypes.WINFUNCTYPE(ctypes.c_bool, w.HWND, w.LPARAM)
BM_CLICK = 0x00F5
RULES = [
    ("Welcome to LiveUpdate", None, "Restart"),  # install the downloaded terminal update
    (None, "Find your company", "Cancel"),  # first-run "open an account" wizard
    ("Wine Mono Installer", None, "&Install"),  # Wine's .NET runtime prompt
    # After an update (build 6380, 2026-12-11) the terminal asked for the password again and the
    # modal dialog froze every MetaTrader5 call. Cancel it: the price feed logs in through the
    # API with MT5_LOGIN / MT5_PASSWORD / MT5_SERVER (investor password), after every restart.
    ("Login", "Save password for quick login", "Cancel"),
]
DEBUGGER = "A debugger has been found"  # cannot be answered: only reported


def text(h: int) -> str:
    n = u.GetWindowTextLengthW(h)
    b = ctypes.create_unicode_buffer(n + 1)
    u.GetWindowTextW(h, b, n + 1)
    return b.value


def children(h: int) -> list[int]:
    out: list[int] = []
    u.EnumChildWindows(h, EnumProc(lambda c, _: out.append(c) or True), 0)
    return out


def visit(h: int, _: int) -> bool:
    if not u.IsWindowVisible(h):
        return True
    title = text(h)
    names = {text(k): k for k in children(h)}
    if any(DEBUGGER in n for n in names):
        print("[mt5] the terminal refused to start: 'A debugger has been found' (Wine version?)")
    for want, marker, button in RULES:
        if (want is None or title == want) and (marker is None or marker in names):
            if button in names:
                u.PostMessageW(names[button], BM_CLICK, 0, 0)
                print(f"[mt5] answered {title or 'dialog'!r}: {button}")
    return True


u.EnumWindows(EnumProc(visit), 0)
