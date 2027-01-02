"""Which proxy answers on a local port, and the lines `veil status` adds about it (#25).

Standard library only: `veil status` must not load the proxy's HTTP dependencies or the key store.
"""

import http.client
import json
import urllib.request

HOST = "127.0.0.1"
DEFAULT_PORT = 8787  # the translating proxy
PASSTHROUGH_PORT = 8788
_ANSWERS = {"ok": "translate", "passthrough": "passthrough"}  # the health body → the mode


def mode(port: int) -> str | None:
    """`translate`, `passthrough`, or None when no veil proxy answers on `port`."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://{HOST}:{port}/_veil/health", timeout=1) as answer:
            return mode_of(answer.status, answer.read(64))
    except (OSError, ValueError, http.client.HTTPException):
        return None


def mode_of(status: int, body: bytes) -> str | None:
    try:
        said = json.loads(body).get("veil") if status == 200 else None
    except (ValueError, AttributeError):
        return None
    return _ANSWERS.get(said) if isinstance(said, str) else None


def status_lines() -> list[str]:
    """Only the usual ports are looked at: a proxy keeps no state file."""
    if mode(DEFAULT_PORT) == "translate":
        lines = [
            f"proxy: translating on port {DEFAULT_PORT} (`veil on` and `veil off` don't change it)"
        ]
    else:
        lines = [f"proxy: not running on port {DEFAULT_PORT}"]
    if mode(PASSTHROUGH_PORT) == "passthrough":
        lines.append(
            f"proxy: PASSTHROUGH on port {PASSTHROUGH_PORT}: "
            "sessions pointed at it send your real details"
        )
    return lines
