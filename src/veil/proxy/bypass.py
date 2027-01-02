"""`veil bypass`: a new Claude Code conversation without the proxy (#25, design in #21).

It passes no options to Claude Code: `--resume`, `--continue` or `--fork-session` would send a
conversation that was started translated, now with real details. Only the child loses the proxy
settings. Confirming needs a person at a terminal.
"""

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from urllib.parse import urlsplit

from veil import ui
from veil.errors import Aborted, VeilError
from veil.exitcodes import ExitCode

WORD = "unprotected"
_BASE_URL = "ANTHROPIC_BASE_URL"
_CUSTOM_HEADERS = "ANTHROPIC_CUSTOM_HEADERS"
_THIS_MACHINE = frozenset({"127.0.0.1", "localhost", "::1"})


def child_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The environment without the proxy: a base URL on this machine and veil's header go."""
    env = dict(environ)
    if urlsplit(env.get(_BASE_URL, "")).hostname in _THIS_MACHINE:
        del env[_BASE_URL]
    kept = [
        line
        for line in env.pop(_CUSTOM_HEADERS, "").splitlines()
        if line.strip() and not line.strip().lower().startswith("x-veil")
    ]
    if kept:
        env[_CUSTOM_HEADERS] = "\n".join(kept)
    return env


def launch(
    *,
    umask: int | None = None,
    execute: Callable[[str, list[str], dict[str, str]], object] = os.execve,
    which: Callable[[str], str | None] = shutil.which,
) -> int:
    """`umask` is the user's own, from before veil narrowed it: Claude Code writes their files."""
    if not ui.confirm_typed(
        "Start Claude Code WITHOUT the proxy? It will send your real details.", WORD
    ):
        raise Aborted("not started (confirmation not given)")
    claude = which("claude")
    if claude is None:
        raise VeilError("`claude` was not found on PATH", exit_code=ExitCode.USAGE)
    ui.err("veil: this Claude Code session is NOT protected: your real details are sent.")
    ui.err("veil: don't use /resume in it to open a conversation you had through the proxy.")
    sys.stdout.flush()
    sys.stderr.flush()
    if umask is not None:
        os.umask(umask)
    execute(claude, ["claude"], child_env(os.environ))
    return int(ExitCode.OK)  # only when `execute` returns, which `execve` never does
