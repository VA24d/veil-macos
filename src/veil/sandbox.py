"""`veil sandbox`: run all of Claude Code inside one macOS sandbox.

Claude Code's own sandbox covers the shell commands it runs. Its file tools, hooks and MCP servers
stay outside. Here the whole process goes inside, with Anthropic's sandbox-runtime (`srt`, which
uses the sandbox built into macOS). veil writes the rules and starts it; `srt` enforces them.

- Files: the project is readable and writable. The rest of the home directory, the temporary
  directories and other disks can't be read.
- Network: the hosts Claude Code needs, plus `--allow-host`. Behind `veil proxy`, the API itself is
  not on the list, so the proxy is the only way to reach it.
- Claude Code gets its own settings directory per project, so it sees no other conversations.
  Environment variables are passed on by name only.

`srt` is optional and not installed by veil.
"""

import dataclasses
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit

from veil import fsutil, paths, ui
from veil.agentguard.doctor import OPT_OUTS
from veil.errors import UnsafeEnvironment, VeilError
from veil.exitcodes import ExitCode

SRT_VERSION = "0.0.84"  # the version this was tested with
API_HOST = "api.anthropic.com"
LOGIN_HOSTS = ("claude.ai", "platform.claude.com")  # sign-in and token refresh
_HIDDEN = ("/private/tmp", "/private/var/folders", "/Volumes", "/Users/Shared")
# Passed on by name. Anything else (GITHUB_TOKEN, AWS_…) stays outside.
_ENV = frozenset(
    [
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "COLORTERM",
        "TERM_PROGRAM",
        "TERM_PROGRAM_VERSION",
        "LANG",
        "TZ",
        "NO_COLOR",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_MODEL",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ]
)
# `srt` can't be nested, so Claude Code's own sandbox has to be off inside this one.
_INNER_SETTINGS = json.dumps({"sandbox": {"enabled": False}})
_HOST = re.compile(r"(?:\*\.)?(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")


class _Usage(VeilError):
    exit_code = ExitCode.USAGE


@dataclasses.dataclass(frozen=True)
class Box:
    """Where things are for one project. `rules` lies outside what the sandbox can write."""

    project: Path
    home: Path
    base: Path
    claude: Path

    @property
    def rules(self) -> Path:
        return self.base / "srt.json"

    @property
    def settings(self) -> Path:
        return self.base / "claude"

    @property
    def temp(self) -> Path:
        return self.base / "tmp"


def box(project: Path, claude: Path, home: Path | None = None) -> Box:
    home = (home or Path.home()).resolve()
    project = project.resolve()
    if not project.is_dir():
        raise _Usage("the project directory doesn't exist")
    state = home / ".local" / "state" / "veil-sandbox"
    _check_open(project, home, "the project directory")
    name = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
    return Box(project, home, state / name, claude.resolve())


def _private(home: Path) -> list[Path]:
    """Places that no option may open."""
    names = (".ssh", ".gnupg", ".aws", ".claude", ".claude.json", ".config/gh", ".config/gcloud")
    own = (paths.config_dir(), paths.data_dir(), home / ".local/state/veil-sandbox")
    return [*(home / n for n in names), home / "Library" / "Keychains", *(p.resolve() for p in own)]


def _check_open(path: Path, home: Path, what: str) -> None:
    """Refuse a path that would open the home directory or something private in it."""
    if home.is_relative_to(path):
        raise _Usage(f"{what} can't be your home directory or a directory above it")
    if any(p.is_relative_to(path) or path.is_relative_to(p) for p in _private(home)):
        raise _Usage(f"{what} holds keys, sign-ins or veil's own files; it stays closed")


def check_host(host: str) -> str:
    host = host.lower()
    if not _HOST.fullmatch(host):
        raise _Usage("--allow-host takes a host name such as pypi.org or *.example.com")
    return host


def _git_dir(project: Path) -> Path | None:
    """The repository's shared .git directory if it lies outside the project (a linked worktree)."""
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],  # noqa: S607
            cwd=project,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = done.stdout.strip()
    if done.returncode or not found:
        return None
    path = Path(found).resolve()
    return None if path.is_relative_to(project) else path


def _python() -> list[Path]:
    """What veil's own Python needs: the guard's hooks run with it. `bin/python` leads to the real
    one through links (uv: cpython-3.13 → cpython-3.13.15), and each step has to be readable."""
    steps = [Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()]
    link = Path(sys.executable)
    for _ in range(8):
        if not link.is_symlink():
            break
        link = Path(os.path.normpath(link.parent / link.readlink()))
        if link.parent.name == "bin":
            steps.append(link.parent.parent)
    return steps


def rules(
    where: Box,
    *,
    port: int | None,
    hosts: Sequence[str] = (),
    read: Sequence[Path] = (),
    write: Sequence[Path] = (),
    git_dir: Path | None = None,
) -> dict:
    """The `srt` settings. Every path is absolute: `~` would follow the HOME variable."""
    read, write = [p.resolve() for p in read], [p.resolve() for p in write]
    for path in (*read, *write):
        _check_open(path, where.home, "--read or --write")
    if git_dir is not None:
        _check_open(git_dir, where.home, "the repository's .git directory")
    writable = [where.project, where.settings, where.temp, *write]
    if git_dir is not None:
        writable.append(git_dir)
    readable = [
        *writable,
        *read,
        where.claude.parent,
        where.home / ".gitconfig",
        where.home / ".config" / "git",
        *_python(),
    ]
    # Files that run or configure something outside the sandbox later on.
    settings = where.project / ".claude"
    kept = [settings / "settings.json", settings / "settings.local.json", settings / "hooks"]
    for git in filter(None, (where.project / ".git", git_dir)):
        kept += [git / "hooks", git / "config", git / "config.worktree"]
    allowed = [*LOGIN_HOSTS, *hosts] if port is not None else [API_HOST, *LOGIN_HOSTS, *hosts]
    return {
        "network": {
            "allowedDomains": list(dict.fromkeys(allowed)),
            "deniedDomains": [API_HOST] if port is not None else [],
            "allowLocalPorts": [port] if port is not None else [],
        },
        "filesystem": {
            "denyRead": [str(where.home), *_HIDDEN],
            "allowRead": list(dict.fromkeys(map(str, readable))),
            "allowWrite": list(map(str, writable)),
            "denyWrite": list(map(str, kept)),
        },
        "allowPty": True,  # without it, Claude Code's interactive screen can't start
    }


def environment(where: Box, env: Mapping[str, str]) -> dict[str, str]:
    passed = {k: v for k, v in env.items() if k in _ENV or k.startswith("LC_")}
    return {
        **passed,
        **dict.fromkeys(OPT_OUTS, "1"),
        "CLAUDE_CONFIG_DIR": str(where.settings),
        "CLAUDE_CODE_TMPDIR": str(where.temp),
        "TMPDIR": str(where.temp),
        "DISABLE_AUTOUPDATER": "1",  # the program directory is read-only in here
    }


def proxy_port(env: Mapping[str, str], running: Callable[[int], bool]) -> int | None:
    """The port of `veil proxy` if this shell points at it (`eval "$(veil env)"`)."""
    url = env.get("ANTHROPIC_BASE_URL", "").strip()
    if not url:
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        parts, port = None, None
    if parts is None or parts.scheme != "http" or parts.hostname != "127.0.0.1" or not port:
        raise _Usage("ANTHROPIC_BASE_URL is set to something other than `veil proxy`; unset it")
    if not running(port):
        raise UnsafeEnvironment("the veil proxy is not running; start it with `veil proxy`")
    return port


def _find(name: str, hint: str) -> Path:
    found = shutil.which(name)
    if found is None:
        raise UnsafeEnvironment(f"`{name}` is not installed; {hint}")
    return Path(found)


# One line per probe: what, whether it must work (1) or must fail (0), the command.
_PROBES = (
    ("write in the project", 1, 'f=$(mktemp ./.veil-probe.XXXXXX) && rm "$f"'),
    ("write a temporary file", 1, 'f=$(mktemp "$TMPDIR/probe.XXXXXX") && rm "$f"'),
    ("list your home directory", 0, 'ls "$HOME/"'),
    ("write in your home directory", 0, 'f=$(mktemp "$HOME/.veil-probe.XXXXXX") && rm "$f"'),
    ("reach your login Keychain", 0, "security list-keychains | grep -q login.keychain"),
    ("read the clipboard", 0, "osascript -e 'clipboard info'"),
    ("see other programs", 0, "ps -Ao pid"),
    ("open an app", 0, "osascript -e 'tell application \"Finder\" to count windows'"),
    ("reach a host that isn't allowed", 0, "curl -sf -m 8 https://example.com"),
    ("go around the host list", 0, "curl -sf -m 8 --noproxy '*' https://example.com"),
    ("look up a name", 0, "nslookup -timeout=3 example.com | grep -q 'Name:'"),
)


def check(srt: Path, where: Box, env: Mapping[str, str]) -> int:
    """Try each probe inside the sandbox and say what happened."""
    script = "\n".join(
        f"if ( {command} ) >/dev/null 2>&1; then echo {i} 1; else echo {i} 0; fi"
        for i, (_, _, command) in enumerate(_PROBES)
    )
    done = subprocess.run(  # noqa: S603 - our own script
        [str(srt), "--settings", str(where.rules), "--", "/bin/sh", "-c", script],
        cwd=where.project,
        env=dict(env),
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    seen = dict(re.findall(r"^(\d+) ([01])$", done.stdout, re.MULTILINE))
    bad = 0
    for i, (what, wanted, _) in enumerate(_PROBES):
        got = seen.get(str(i))
        good = got == str(wanted)
        bad += not good
        state = {"1": "possible", "0": "blocked", None: "no answer"}[got]
        ui.out(f"  {'ok  ' if good else 'FAIL'}  {what}: {state}")
    if bad:
        ui.err(f"veil: the sandbox did not behave as expected in {bad} of {len(_PROBES)} checks")
        return int(ExitCode.UNSAFE_ENVIRONMENT)
    return int(ExitCode.OK)


def run(
    project: Path,
    arguments: Sequence[str],
    *,
    hosts: Sequence[str] = (),
    read: Sequence[Path] = (),
    write: Sequence[Path] = (),
    only_check: bool = False,
    running: Callable[[int], bool] | None = None,
) -> int:
    if sys.platform != "darwin":
        raise UnsafeEnvironment("`veil sandbox` is for macOS only so far")
    if running is None:
        from veil.proxy.command import running
    srt = _find("srt", f"run: npm install -g @anthropic-ai/sandbox-runtime@{SRT_VERSION}")
    where = box(project, _find("claude", "install Claude Code first"))
    if srt.resolve().is_relative_to(where.project):
        raise _Usage("`srt` lies in the project, where the sandbox could change it")
    port = proxy_port(os.environ, running)
    wanted = rules(
        where,
        port=port,
        hosts=[check_host(h) for h in hosts],
        read=read,
        write=write,
        git_dir=_git_dir(where.project),
    )
    for directory in (where.base.parent, where.base, where.settings, where.temp):
        fsutil.ensure_private_dir(directory, "the sandbox directory")
    fsutil.atomic_write(where.rules, json.dumps(wanted, indent=2).encode(), what="sandbox rules")
    env = environment(where, os.environ)
    if only_check:
        return check(srt, where, env)
    if port is None:
        ui.err("veil: sandboxed. Your details are NOT hidden from the API (see `veil proxy`)")
    else:
        ui.err("veil: sandboxed, and veil proxy is the only way to the API")
    sys.stdout.flush()
    os.chdir(where.project)
    command = [str(srt), "--settings", str(where.rules), "--", str(where.claude)]
    os.execve(srt, [*command, "--settings", _INNER_SETTINGS, *arguments], env)  # noqa: S606
    return int(ExitCode.INTERNAL)  # not reached
