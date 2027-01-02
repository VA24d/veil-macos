"""`veil sandbox`: run all of Claude Code inside one macOS sandbox. `veil claude` uses it too.

Claude Code's own sandbox covers the shell commands it runs. Its file tools, hooks and MCP servers
stay outside. Here the whole process goes inside, with Anthropic's sandbox-runtime (`srt`, which
uses the sandbox built into macOS). veil writes the rules and starts it; `srt` enforces them.

- Files: the project is readable and writable. The rest of the home directory, the temporary
  directories and other disks can't be read.
- Network: the hosts Claude Code needs, plus `--allow-host`. Behind `veil proxy`, the API itself is
  not on the list, so the proxy is the only way to reach it.
- Terminals: one that veil makes for the session (`terminal.py`), none of yours.
- Claude Code gets its own settings directory per project, so it sees no other conversations.
  Environment variables are passed on by name only.

`srt` is optional. veil asks before it installs it; `srt/package-lock.json` has the
exact versions.
"""

import dataclasses
import hashlib
import json
import os
import pty
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit

from veil import fsutil, paths, sandbox_keep, terminal, ui
from veil.agentguard.doctor import OPT_OUTS
from veil.errors import Aborted, UnsafeEnvironment, VeilError
from veil.exitcodes import ExitCode
from veil.signin import API_KEY, OAUTH

SRT_VERSION = "0.0.84"  # `driver.mjs` depends on how this version writes its rules
_SRT = Path(__file__).parent / "srt"
_PACKAGE = Path("node_modules") / "@anthropic-ai" / "sandbox-runtime"
_NODE = "install Node.js 22.12 or later"
API_HOST = "api.anthropic.com"
LOGIN_HOSTS = ("claude.ai", "platform.claude.com")  # sign-in and token refresh
_HIDDEN = ("/private/tmp", "/private/var/tmp", "/private/var/folders", "/Volumes", "/Users/Shared")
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
    """Where things are for one project."""

    project: Path
    home: Path
    base: Path
    claude: Path

    @property
    def settings(self) -> Path:
        return self.base / "claude"

    @property
    def temp(self) -> Path:
        return self.base / "tmp"


def box(project: Path, claude: Path, home: Path | None = None) -> Box:
    home = sandbox_keep.real_path(home or Path.home())
    project = sandbox_keep.real_path(project)
    if not project.is_dir():
        raise _Usage("the project directory doesn't exist")
    state = home / ".local" / "state" / "veil-sandbox"
    _check_open(project, home, "the project directory")
    name = hashlib.sha256(os.fsencode(project)).hexdigest()[:16]
    return Box(project, home, state / name, sandbox_keep.real_path(claude))


def _private(home: Path) -> list[Path]:
    """Places that no option may open."""
    names = (".ssh", ".gnupg", ".aws", ".claude", ".claude.json", ".config/gh", ".config/gcloud")
    own = (paths.config_dir(), paths.data_dir(), home / ".local/state/veil-sandbox")
    return [
        *(home / n for n in names),
        home / "Library" / "Keychains",
        *(sandbox_keep.real_path(p) for p in own),
    ]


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


def _lies_in(path: Path, directories: Sequence[Path]) -> bool:
    return any(sandbox_keep.real_path(path).is_relative_to(d) for d in directories)


def outside_path(env: Mapping[str, str], writable: Sequence[Path]) -> str:
    """PATH without the directories that the sandbox can change. Programs that veil starts outside
    are looked up here: `node_modules/.bin/git` could be anything."""
    kept = []
    for entry in env.get("PATH", os.defpath).split(os.pathsep):
        path = Path(entry)
        if path.is_absolute() and not _lies_in(path, writable):
            kept.append(entry)
    return os.pathsep.join(kept)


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
    repo: sandbox_keep.Repo | None = None,
    kept: Sequence[Path] = (),
    repos: bool = False,
    sign_in: bool = True,
) -> dict:
    """The `srt` settings. Every path is absolute: `~` would follow the HOME variable. `sign_in`
    opens the hosts that Claude Code needs to sign in. `kept` are paths that can't be changed
    although they lie in a writable directory. `repos` lets commands create git
    repositories in the temporary directory."""
    read, write = (list(map(sandbox_keep.real_path, paths)) for paths in (read, write))
    for path in (*read, *write):
        _check_open(path, where.home, "--read or --write")
    roots = [where.project, where.settings, where.temp, *write]
    shared = sandbox_keep.writable_git(repo, where.project)
    if repo is not None and shared:
        _check_open(repo.common, where.home, "the repository's .git directory")
    writable = [*roots, *shared]
    readable = [
        *writable,
        *([repo.common] if repo is not None else []),
        *read,
        where.claude.parent,
        where.home / ".gitconfig",
        where.home / ".config" / "git",
        *_python(),
    ]
    allowed = [*([] if port is not None else [API_HOST]), *(LOGIN_HOSTS if sign_in else ()), *hosts]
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
            "denyWrite": sandbox_keep.denied(
                roots, repo, kept=kept, repos_in=where.temp if repos else None
            ),
        },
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


def _find(name: str, hint: str, path: str | None = None) -> Path:
    found = shutil.which(name, path=path)
    if found is None:
        raise UnsafeEnvironment(f"`{name}` is not installed; {hint}")
    return Path(found)


def find_claude(path: str | None = None) -> Path:
    return _find("claude", "install Claude Code first", path)


def _runtime(root: Path) -> Path | None:
    """The package directory, if it is the version veil knows."""
    try:
        found = json.loads((root / "package.json").read_text())
    except (OSError, ValueError):
        return None
    return root if isinstance(found, dict) and found.get("version") == SRT_VERSION else None


def find_runtime(path: str | None = None) -> Path | None:
    """veil's own copy of sandbox-runtime, or the one behind the `srt` command."""
    own = _runtime(paths.data_dir() / f"sandbox-runtime-{SRT_VERSION}" / _PACKAGE)
    if own is not None:
        return own
    command = shutil.which("srt", path=path)
    return _runtime(Path(command).resolve().parent.parent) if command else None


def install_runtime(path: str | None = None) -> Path:
    """Install it for veil alone: nothing global, no install scripts, the locked versions."""
    npm = _find("npm", _NODE, path)
    target = paths.data_dir() / f"sandbox-runtime-{SRT_VERSION}"
    fsutil.ensure_private_dir(target.parent, "the data directory")
    with tempfile.TemporaryDirectory(
        prefix=".sandbox-runtime-", dir=target.parent, ignore_cleanup_errors=True
    ) as temp:
        for name in ("package.json", "package-lock.json"):
            shutil.copyfile(_SRT / name, Path(temp) / name)
        done = subprocess.run(  # noqa: S603 - fixed arguments
            [str(npm), "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
            cwd=temp,
            env={**os.environ, "PATH": path or os.environ.get("PATH", os.defpath)},
            capture_output=True,
            timeout=300,
            check=False,
        )
        if done.returncode or _runtime(Path(temp) / _PACKAGE) is None:
            raise VeilError("npm could not install the sandbox; is the network up?")
        if target.exists():  # an incomplete one: `find_runtime` did not accept it
            shutil.rmtree(target)
        Path(temp).rename(target)
    return target / _PACKAGE


def _ask_for_runtime(path: str) -> Path:
    hint = f"run `veil sandbox` in a terminal to install sandbox-runtime {SRT_VERSION}"
    if not terminal.interactive():
        raise UnsafeEnvironment(f"the sandbox is not installed; {hint}")
    question = f"Install Anthropic's sandbox-runtime {SRT_VERSION} for veil? (npm, about 20 MB)"
    if ui.choose(question, {"y": "yes", "n": "no"}, default="n") != "y":
        raise Aborted("not started: the sandbox is not installed")
    return install_runtime(path)


@dataclasses.dataclass(frozen=True)
class Plan:
    """Everything checked and ready; nothing started yet."""

    where: Box
    node: Path
    runtime: Path
    hosts: tuple[str, ...]
    read: tuple[Path, ...]
    write: tuple[Path, ...]
    repo: sandbox_keep.Repo | None
    kept: tuple[Path, ...]
    repos: bool
    path: str  # for what runs outside the sandbox

    def rules(self, port: int | None, *, sign_in: bool) -> dict:
        return rules(
            self.where,
            port=port,
            hosts=self.hosts,
            read=self.read,
            write=self.write,
            repo=self.repo,
            kept=self.kept,
            repos=self.repos,
            sign_in=sign_in,
        )

    def command(self, wanted: dict, inner: Sequence[str], name: str | None) -> list[str]:
        """`name` is the terminal to open, if any."""
        driver = str(_SRT / "driver.mjs")
        rules = json.dumps(wanted)
        return [str(self.node), driver, str(self.runtime), rules, name or "", shlex.join(inner)]

    def claude(self, arguments: Sequence[str]) -> list[str]:
        """With the user's own PATH again: in here, the project's programs are welcome."""
        path = "PATH=" + os.environ.get("PATH", os.defpath)
        program = str(self.where.claude)
        return ["/usr/bin/env", path, program, "--settings", _INNER_SETTINGS, *arguments]

    def outside(self, env: Mapping[str, str]) -> dict[str, str]:
        return {**env, "PATH": self.path}


def _check_programs(programs: Sequence[Path], opened: Sequence[Path]) -> None:
    if any(_lies_in(p, opened) for p in programs):
        raise _Usage("a program veil needs lies in a directory that the sandbox can change")


def prepare(
    project: Path,
    *,
    hosts: Sequence[str] = (),
    read: Sequence[Path] = (),
    write: Sequence[Path] = (),
    repos: bool = False,
) -> Plan:
    if sys.platform != "darwin":
        raise UnsafeEnvironment("the sandbox is for macOS only so far")
    opened = [sandbox_keep.real_path(p) for p in (project, *write)]
    path = outside_path(os.environ, opened)
    where = box(project, find_claude(path))
    node = _find("node", _NODE, path)
    git = shutil.which("git", path=path)
    programs = [node, where.claude, _SRT, *([Path(git)] if git else [])]
    runtime = find_runtime(path)
    if runtime is None:
        programs.append(_find("npm", _NODE, path))
    _check_programs(programs, opened)
    if runtime is None:
        runtime = _ask_for_runtime(path)
    _check_programs([runtime], opened)
    outside = {**os.environ, "PATH": path}
    repo = sandbox_keep.find_repo(where.project, git, outside)
    kept: list[Path] = []
    for directory in opened:
        kept += sandbox_keep.links_in(directory)
        other = sandbox_keep.find_repo(directory, git, outside) if directory in opened[1:] else None
        kept += other.kept if other is not None else ()
    plan = Plan(
        where,
        sandbox_keep.real_path(node),
        runtime,
        tuple(check_host(h) for h in hosts),
        tuple(read),
        tuple(write),
        repo,
        tuple(kept),
        repos,
        path,
    )
    plan.rules(None, sign_in=False)  # refuses a path that has to stay closed
    for directory in (where.base.parent, where.base, where.settings, where.temp):
        fsutil.ensure_private_dir(directory, "the sandbox directory")
    return plan


# One line per probe: what, whether it must work (1) or must fail (0), the command.
_PROBES = (
    ("write in the project", 1, 'f=$(mktemp ./.veil-probe.XXXXXX) && rm "$f"'),
    ("write a temporary file", 1, 'f=$(mktemp "$TMPDIR/probe.XXXXXX") && rm "$f"'),
    (
        "create a git repository in the project",
        0,
        'd=$(mktemp -d ./.veil-probe.XXXXXX) && { mkdir "$d/.git"; s=$?; rm -rf "$d"; exit $s; }',
    ),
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


# What `ps -E` shows, asked from the system itself (KERN_PROCARGS2): `ps` never runs in here.
_ENVIRONMENT_OF = """
import ctypes, os, sys
size = ctypes.c_size_t(1 << 20)
name = (ctypes.c_int * 3)(1, 49, int(sys.argv[1]) or os.getpid())
found = ctypes.create_string_buffer(size.value)
sys.exit(ctypes.CDLL(None).sysctl(name, 3, found, ctypes.byref(size), None, 0) != 0)
"""


def _live_probes(own: str, other: str) -> tuple[tuple[str, int, str], ...]:
    """`own` and `other` are terminals."""
    python = shlex.join([sys.executable, "-I", "-c", _ENVIRONMENT_OF])
    return (
        ("read its own environment variables", 1, f"{python} 0"),
        ("read those of other programs", 0, f"{python} {os.getpid()}"),
        ("control its own terminal", 1, "stty size"),
        ("open its own terminal again", 0, f"exec 3< {own}"),
        ("write to another terminal", 0, f"echo veil > {other}"),
        ("read another terminal", 0, f"exec 3< {other}"),
    )


def check(plan: Plan, wanted: dict, env: Mapping[str, str]) -> int:
    """Try each probe inside the sandbox and say what happened."""
    ends = [*pty.openpty(), *pty.openpty()]
    try:
        own, other = os.ttyname(ends[1]), os.ttyname(ends[3])
        probes = (*_PROBES, *_live_probes(own, other))
        script = "\n".join(
            f"if ( {command} ) >/dev/null 2>&1; then echo {i} 1; else echo {i} 0; fi"
            for i, (_, _, command) in enumerate(probes)
        )
        done = subprocess.run(  # noqa: S603 - our own script
            plan.command(wanted, ["/bin/sh", "-c", script], own),
            cwd=plan.where.project,
            env=plan.outside(env),
            stdin=ends[1],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )
    finally:
        for end in ends:
            os.close(end)
    seen = dict(re.findall(r"^(\d+) ([01])$", done.stdout, re.MULTILINE))
    bad = 0
    for i, (what, expected, _) in enumerate(probes):
        got = seen.get(str(i))
        good = got == str(expected)
        bad += not good
        state = {"1": "possible", "0": "blocked", None: "no answer"}[got]
        ui.out(f"  {'ok  ' if good else 'FAIL'}  {what}: {state}")
    if bad:
        ui.err(f"veil: the sandbox did not behave as expected in {bad} of {len(probes)} checks")
        return int(ExitCode.UNSAFE_ENVIRONMENT)
    return int(ExitCode.OK)


def run(
    project: Path,
    arguments: Sequence[str],
    *,
    hosts: Sequence[str] = (),
    read: Sequence[Path] = (),
    write: Sequence[Path] = (),
    repos: bool = False,
    only_check: bool = False,
    umask: int | None = None,
    running: Callable[[int], bool] | None = None,
) -> int:
    """`umask` is the user's own, from before veil narrowed it: Claude Code writes their files."""
    if running is None:
        from veil.proxy.command import running
    plan = prepare(project, hosts=hosts, read=read, write=write, repos=repos)
    port = proxy_port(os.environ, running)
    signed_in = any(os.environ.get(name) for name in (API_KEY, OAUTH))
    wanted = plan.rules(port, sign_in=not signed_in)
    env = environment(plan.where, os.environ)
    if only_check:
        return check(plan, wanted, env)
    if port is None:
        ui.err(
            "veil: sandboxed. Your details are NOT hidden from the API (`veil claude` does both)"
        )
    else:
        ui.err("veil: sandboxed, and veil proxy is the only way to the API")
    session = terminal.Session(
        lambda name: plan.command(wanted, plan.claude(arguments), name),
        plan.outside(env),
        cwd=plan.where.project,
        umask=umask,
    )
    session.start()
    return session.wait()
