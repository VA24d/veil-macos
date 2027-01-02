"""The Claude sign-in for `veil claude`: kept outside the sandbox.

`claude setup-token` makes a token for your Claude subscription that lasts a year. veil keeps it
encrypted with your veil key. The proxy adds it to each request on the way out, and Claude Code gets
a placeholder. So one sign-in serves every project, and a command in the sandbox can neither read it
nor send data to someone else's account with a key of its own: the proxy replaces that as well.
"""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from veil import fsutil, terminal, ui
from veil.crypto import age
from veil.errors import VeilError
from veil.exitcodes import ExitCode

FILE = "claude-signin.age"
PLACEHOLDER = "veil-adds-the-real-one-outside-the-sandbox"
OAUTH = "CLAUDE_CODE_OAUTH_TOKEN"
API_KEY = "ANTHROPIC_API_KEY"
_WHAT = "the saved sign-in"
_TOKEN = re.compile(r"sk-ant-oat[0-9]{2}-[A-Za-z0-9_-]{60,}")
_ESCAPES = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-_]")
_WIDE = 240  # so that the token is not broken into two lines


@dataclass(frozen=True)
class Credential:
    """`variable` is what Claude Code reads, `header` is what the API gets."""

    variable: str
    secret: str = field(repr=False)

    @property
    def header(self) -> tuple[str, str]:
        if self.variable == API_KEY:
            return ("x-api-key", self.secret)
        return ("authorization", f"Bearer {self.secret}")


def find(config: Path, identity: age.Identity, env: Mapping[str, str]) -> Credential | None:
    """The saved sign-in; without one, what this shell has."""
    path = config / FILE
    if os.path.lexists(path):
        data = fsutil.read_private(path, 8192, _WHAT)
        return Credential(OAUTH, age.decrypt(data, identity).decode("ascii"))
    for variable in (API_KEY, OAUTH):  # the order Claude Code uses
        if value := env.get(variable, "").strip():
            return Credential(variable, value)
    return None


def save(config: Path, recipient: str, token: str) -> Credential:
    token = token.strip()
    if not _TOKEN.fullmatch(token):
        raise VeilError(
            "that is not a token from `claude setup-token`; nothing was saved",
            exit_code=ExitCode.USAGE,
        )
    fsutil.ensure_private_dir(config, "the config directory")
    fsutil.atomic_write(config / FILE, age.encrypt(token.encode(), recipient), what=_WHAT)
    return Credential(OAUTH, token)


def forget(config: Path) -> bool:
    path = config / FILE
    if not os.path.lexists(path):
        return False
    return fsutil.secure_remove(path, _WHAT)


def token_in(output: bytes) -> str | None:
    """The token `claude setup-token` printed, if it is there in one piece."""
    found = set(_TOKEN.findall(_ESCAPES.sub(b" ", output).decode("utf-8", "replace")))
    return found.pop() if len(found) == 1 else None


def sign_in(config: Path, recipient: str, claude: Path, env: Mapping[str, str]) -> Credential:
    """Run `claude setup-token` outside the sandbox and keep what it makes."""
    ui.require_tty("veil claude --sign-in")
    ui.err("veil: signing in once for all projects, with `claude setup-token`")
    output = bytearray()
    session = terminal.Session(
        lambda _tty: [str(claude), "setup-token"],
        env,
        cwd=Path.home(),
        columns=_WIDE,
        seen=output.extend,
    )
    session.start()
    if session.wait():
        raise VeilError("`claude setup-token` did not finish; nothing was saved")
    token = token_in(bytes(output)) or ui.prompt_secret("Paste the token it shows (not echoed)")
    credential = save(config, recipient, token)
    ui.err("veil: saved, encrypted with your veil key. `veil claude --sign-out` deletes it")
    return credential
