"""Every reason code a strategy can emit must be translated in the frontend (ar + en)."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
STRATEGIES = ROOT / "backend" / "app" / "strategies"
I18N = ROOT / "frontend" / "assets" / "i18n"


def emitted_codes() -> set[str]:
    codes: set[str] = set()
    for file in STRATEGIES.glob("*.py"):
        codes |= set(re.findall(r'Reason\(\s*"([a-z_]+)"', file.read_text(encoding="utf-8")))
        # Conditional codes: Reason("a" if up else "b")
        for a, b in re.findall(
            r'Reason\(\s*"([a-z_]+)" if \w+ else "([a-z_]+)"', file.read_text(encoding="utf-8")
        ):
            codes |= {a, b}
    return codes


@pytest.mark.parametrize("lang", ["ar", "en"])
def test_reason_codes_are_translated(lang: str) -> None:
    reasons = json.loads((I18N / f"{lang}.json").read_text(encoding="utf-8"))["reason"]
    codes = emitted_codes()
    assert codes >= {"trend_up", "trend_down", "pullback_ema", "rsi_pullback", "asian_range_break"}
    missing = sorted(codes - set(reasons))
    assert not missing, f"untranslated reason codes in {lang}.json: {missing}"
