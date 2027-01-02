"""`veil sandbox`: run all of Claude Code inside one macOS sandbox. `veil claude` uses it too.

Claude Code's own sandbox covers the shell commands it runs. Its file tools, hooks and MCP servers
stay outside. Here the whole process goes inside. veil writes the rules (`seatbelt.py`) for the
sandbox built into macOS, and the kernel enforces them, for every command started inside as well.

- Files: the project, and nothing else of yours, for reading and writing. Programs and system files
  can be read, because nothing runs without them.
- Network: nothing but veil's proxy and the hosts on a list (`egress.py`).
- Terminals: one that veil makes for the session (`terminal.py`), none of yours.
- Claude Code gets its own settings directory per project, so it sees no other conversations.
  Environment variables are passed on by name only.

Apple may change the rules' meaning without notice. So veil tries a few things that must fail before
each start (`guard_start`), and runs the whole check once after each update of macOS.
"""

import contextlib
import dataclasses
import hashlib
import json
import os
import platform
import pty
import re
import shlex
import shutil
import socket
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit

from veil import egress, fsutil, paths, sandbox_keep, seatbelt, terminal, ui
from veil.agentguard.doctor import OPT_OUTS
from veil.errors import UnsafeEnvironment, VeilError
from veil.exitcodes import ExitCode
from veil.signin import API_KEY, OAUTH

API_HOST = "api.anthropic.com"
LOGIN_HOSTS = ("claude.ai", "platform.claude.com")  # sign-in and token refresh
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
# macOS refuses a sandbox in a sandbox, so Claude Code's own sandbox has to be off inside this one.
_INNER_SETTINGS = json.dumps({"sandbox": {"enabled": False}})
_HOST = re.compile(r"(?:\*\.)?(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z0-9]")


# Rules an administrator sets for one user. Those for everyone are in `seatbelt.py`.
_MANAGED = Path("/Library/Managed Preferences")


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

    @property
    def gitconfig(self) -> Path:
        return self.base / "gitconfig"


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
    ports: Sequence[int],
    read: Sequence[Path] = (),
    write: Sequence[Path] = (),
    repo: sandbox_keep.Repo | None = None,
    kept: Sequence[Path] = (),
    repos: bool = False,
) -> seatbelt.Rules:
    """`ports` on this Mac are the only way out. `kept` are paths that can't be changed although
    they lie in a writable directory. `repos` lets commands create git repositories in the temporary
    directory."""
    read, write = (list(map(sandbox_keep.real_path, paths)) for paths in (read, write))
    for path in (*read, *write):
        _check_open(path, where.home, "--read or --write")
    roots = [where.project, where.settings, where.temp, *write]
    shared = sandbox_keep.writable_git(repo, where.project)
    if repo is not None and shared:
        _check_open(repo.common, where.home, "the repository's .git directory")
    try:
        return seatbelt.Rules(
            read=[
                *([repo.common] if repo is not None else []),
                *read,
                _program(where.claude),
                where.gitconfig,
                _MANAGED / where.home.name / "com.anthropic.claudecode.plist",
                *_python(),
            ],
            write=[*roots, *shared],
            kept=sandbox_keep.kept(roots, repo, also=kept, repos_in=where.temp if repos else None),
            ports=ports,
        )
    except ValueError:
        raise _Usage("a directory with a control character in its name can't be used") from None


def _program(claude: Path) -> Path:
    """Claude Code's own files: one file, or the npm package around it."""
    for directory in claude.parents:
        if directory.name == "claude-code" and directory.parent.name == "@anthropic-ai":
            return directory
    return claude


def environment(
    where: Box, env: Mapping[str, str], *, filter_port: int | None = None
) -> dict[str, str]:
    passed = {k: v for k, v in env.items() if k in _ENV or k.startswith("LC_")}
    return {
        **passed,
        **dict.fromkeys(OPT_OUTS, "1"),
        "CLAUDE_CONFIG_DIR": str(where.settings),
        "CLAUDE_CODE_TMPDIR": str(where.temp),
        # Where Apple's `git`, `cc` and `make` remember the real ones. Never the shared file:
        # outside, they start whatever it says.
        "xcrun_db": str(where.temp / "xcrun_db"),
        "GIT_CONFIG_GLOBAL": str(where.gitconfig),
        "TMPDIR": str(where.temp),
        # Caches in the home directory are closed, and so is `~/.npmrc`, which can hold sign-ins.
        "XDG_CACHE_HOME": str(where.temp / "cache"),
        "PIP_CACHE_DIR": str(where.temp / "cache" / "pip"),
        "npm_config_cache": str(where.temp / "cache" / "npm"),
        "npm_config_userconfig": str(where.temp / "npmrc"),
        "DISABLE_AUTOUPDATER": "1",  # the program directory is read-only in here
        **(egress.environment(filter_port) if filter_port is not None else {}),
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


@dataclasses.dataclass(frozen=True)
class Plan:
    """Everything checked and ready; nothing started yet."""

    where: Box
    hosts: tuple[str, ...]
    read: tuple[Path, ...]
    write: tuple[Path, ...]
    repo: sandbox_keep.Repo | None
    kept: tuple[Path, ...]
    repos: bool
    path: str  # for what runs outside the sandbox

    def rules(self, *ports: int) -> seatbelt.Rules:
        return rules(
            self.where,
            ports=ports,
            read=self.read,
            write=self.write,
            repo=self.repo,
            kept=self.kept,
            repos=self.repos,
        )

    def claude(self, arguments: Sequence[str]) -> list[str]:
        """With the user's own PATH again: in here, the project's programs are welcome."""
        path = "PATH=" + os.environ.get("PATH", os.defpath)
        program = str(self.where.claude)
        return ["/usr/bin/env", path, program, "--settings", _INNER_SETTINGS, *arguments]

    def outside(self, env: Mapping[str, str]) -> dict[str, str]:
        return {**env, "PATH": self.path}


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
    git = shutil.which("git", path=path)
    programs = [where.claude, Path(__file__), Path(sys.executable), *([Path(git)] if git else [])]
    if any(_lies_in(p, opened) for p in programs):
        raise _Usage("a program veil needs lies in a directory that the sandbox can change")
    outside = {**os.environ, "PATH": path}
    repo = sandbox_keep.find_repo(where.project, git, outside)
    kept: list[Path] = []
    for directory in opened:
        kept += sandbox_keep.links_in(directory)
        other = sandbox_keep.find_repo(directory, git, outside) if directory in opened[1:] else None
        kept += other.kept if other is not None else ()
    plan = Plan(
        where,
        tuple(check_host(h) for h in hosts),
        tuple(read),
        tuple(write),
        repo,
        tuple(kept),
        repos,
        path,
    )
    plan.rules()  # refuses a path that has to stay closed
    for directory in (where.base.parent, where.base, where.settings, where.temp):
        fsutil.ensure_private_dir(directory, "the sandbox directory")
    settings = sandbox_keep.harmless_settings(git, outside)
    fsutil.atomic_write(where.gitconfig, settings.encode(), what="the sandbox's git settings")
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
    ("read your git settings", 0, 'cat "$HOME/.gitconfig"'),
    ("list other programs' data", 0, "ls /Library/Application\\ Support || ls /opt/homebrew/var"),
    ("list temporary files of other programs", 0, "ls /private/tmp || ls /private/var/folders"),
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


def check(
    plan: Plan, wanted: seatbelt.Rules, env: Mapping[str, str], *, quiet: bool = False
) -> int:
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
            seatbelt.command(wanted, own, ["/bin/sh", "-c", script]),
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
        if not (quiet and good):
            ui.out(f"  {'ok  ' if good else 'FAIL'}  {what}: {state}")
    if bad:
        ui.err(f"veil: the sandbox did not behave as expected in {bad} of {len(probes)} checks")
        return int(ExitCode.UNSAFE_ENVIRONMENT)
    _remember_system(plan.where)
    return int(ExitCode.OK)


def _system() -> str:
    return f"{platform.mac_ver()[0]} {platform.version()}"


def _remember_system(where: Box) -> None:
    fsutil.atomic_write(where.base / "checked", _system().encode(), what="the sandbox's state")


def _checked(where: Box) -> bool:
    try:
        return (where.base / "checked").read_text() == _system()
    except (OSError, UnicodeDecodeError):
        return False


def guard_start(plan: Plan, wanted: seatbelt.Rules, env: Mapping[str, str]) -> None:
    """Nothing starts unless the sandbox still blocks what it must. Apple doesn't promise that the
    rules keep their meaning."""
    if not _checked(plan.where):
        ui.err("veil: testing the sandbox once for this project and version of macOS")
        if check(plan, wanted, env, quiet=True):
            raise UnsafeEnvironment("the sandbox doesn't protect you on this version of macOS")
        return
    secret = plan.where.base / "checked"  # outside what the sandbox may read
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        tries = (
            'echo x > "$TMPDIR/.veil-start" && cat "$TMPDIR/.veil-start"',
            f"cat {shlex.quote(str(secret))}",
            'ls "$HOME/"',
            f"echo x > {shlex.quote(str(plan.where.base / 'written'))}",
            f"nc -z -G 1 -w 1 127.0.0.1 {port}",
        )
        script = "; ".join(f"( {t} ) >/dev/null 2>&1; echo $?" for t in tries)
        done = subprocess.run(  # noqa: S603 - our own script
            seatbelt.command(wanted, None, ["/bin/sh", "-c", script]),
            cwd=plan.where.project,
            env={**env, "PATH": "/usr/bin:/bin"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    codes = done.stdout.split()
    if len(codes) != len(tries) or codes[0] != "0" or "0" in codes[1:]:
        raise UnsafeEnvironment("the sandbox doesn't block what it must; `--check` shows details")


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
    open_hosts = (
        *([API_HOST] if port is None else []),
        *(() if signed_in else LOGIN_HOSTS),
        *plan.hosts,
    )
    return start(
        plan,
        arguments,
        os.environ,
        hosts=open_hosts,
        port=port,
        only_check=only_check,
        umask=umask,
        say=lambda: ui.err(
            "veil: sandboxed. Your details are NOT hidden from the API (`veil claude` does both)"
            if port is None
            else "veil: sandboxed, and veil proxy is the only way to the API"
        ),
    )


def start(
    plan: Plan,
    arguments: Sequence[str],
    env: Mapping[str, str],
    *,
    hosts: Sequence[str],
    port: int | None,
    only_check: bool = False,
    umask: int | None = None,
    say: Callable[[], None] = lambda: None,
    beside: Callable[[terminal.Session], contextlib.AbstractContextManager] | None = None,
) -> int:
    """Claude Code in the sandbox. `port` is the proxy's. `beside` runs while it does."""
    # Behind the proxy, the API itself stays closed: a wildcard can't open it again.
    never = (API_HOST,) if port is not None else ()
    with contextlib.ExitStack() as cleanup:
        listener = cleanup.enter_context(egress.listen()) if hosts else None
        filter_port = listener.getsockname()[1] if listener is not None else None
        wanted = plan.rules(*(p for p in (port, filter_port) if p is not None))
        inside = environment(plan.where, env, filter_port=filter_port)
        if only_check:
            with egress.serving(listener, hosts, never):
                return check(plan, wanted, inside)
        guard_start(plan, wanted, inside)
        say()
        session = terminal.Session(
            lambda name: seatbelt.command(wanted, name, plan.claude(arguments)),
            plan.outside(inside),
            cwd=plan.where.project,
            umask=umask,
        )
        session.start()  # before any thread: it starts a process
        with egress.serving(listener, hosts, never):
            if beside is None:
                return session.wait()
            with beside(session):
                return session.wait()
