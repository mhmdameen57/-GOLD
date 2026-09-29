"""Arabic log lines must never crash a process whose stdout is a non-UTF-8 pipe (Windows)."""

import os
import subprocess
import sys

SCRIPT = (
    "import app, structlog; structlog.get_logger().info('ai_review', why='دخول: ارتداد من الدعم')"
)


def test_importing_app_makes_stdout_safe_for_arabic() -> None:
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    run = subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, "-c", SCRIPT], capture_output=True, env=env, check=False
    )
    assert run.returncode == 0, run.stderr.decode("utf-8", "replace")
    assert "ارتداد".encode() in run.stdout
