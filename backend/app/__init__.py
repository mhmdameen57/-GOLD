import sys

__version__ = "0.1.0"

# Logs carry Arabic text (AI reasoning, news titles). On Windows a redirected stdout defaults to
# the ANSI code page (cp1252), where printing Arabic raises UnicodeEncodeError and aborts the
# work that was being logged — it silently dropped approved AI reviews. Every entry point
# (API, workers, feed, MCP server) imports this package first.
for _stream in (sys.stdout, sys.stderr):
    if (getattr(_stream, "encoding", "") or "").lower().replace("-", "") != "utf8":
        reconfigure = getattr(_stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="backslashreplace")
