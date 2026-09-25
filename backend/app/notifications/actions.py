"""Signed Telegram action buttons (P5-T08).

The "execute" button carries `x:<signal hex>:<expiry>:<hmac>` (≤ 64 bytes, Telegram's limit).
The HMAC (SECRET_KEY) stops a forged callback from executing an arbitrary signal, and the expiry
is the signal's valid_until, so an old message cannot open a position later. The bot still
checks that the chat is linked, and the execution worker re-checks everything before ordering.
"""

import hashlib
import hmac
import uuid
from datetime import datetime

PREFIX = "x"
SIG_HEX = 16


def _sig(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:SIG_HEX]


def execute_callback(secret: str, signal_id: str, valid_until: datetime) -> str:
    payload = f"{PREFIX}:{uuid.UUID(signal_id).hex}:{int(valid_until.timestamp())}"
    return f"{payload}:{_sig(secret, payload)}"


def parse_execute_callback(secret: str, data: str, now: datetime) -> str | None:
    """The signal id when the button is authentic and not expired, else None."""
    parts = data.split(":")
    if len(parts) != 4 or parts[0] != PREFIX:
        return None
    payload = ":".join(parts[:3])
    if not hmac.compare_digest(parts[3], _sig(secret, payload)):
        return None
    try:
        signal_id, expiry = uuid.UUID(parts[1]), int(parts[2])
    except ValueError:
        return None
    if now.timestamp() >= expiry:
        return None
    return str(signal_id)
