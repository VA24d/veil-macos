"""The rules for the sandbox built into macOS, as text for `/usr/bin/sandbox-exec`.

The kernel enforces them for a program and everything it starts. Nothing is allowed unless it is
listed here, and of the rules that match, the last one decides. Apple doesn't document the language
and calls `sandbox-exec` deprecated, but macOS and the large browsers rely on the same mechanism.
`veil claude --check` tests the result on your Mac.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

# Programs and what they need to run. No home directory, no other disks, no temporary directories,
# and no places where programs keep data: databases, logs, keys, settings of other programs.
_TOOLS = ("bin", "sbin", "lib", "libexec", "opt", "Cellar", "Frameworks", "include", "share")
_SETTINGS = ("ca-certificates", "gitconfig", "openssl@3")
_ETC = (
    "bashrc",
    "gitconfig",
    "group",
    "hosts",
    "irbrc",
    "localtime",
    "manpaths",
    "manpaths.d",
    "passwd",
    "paths",
    "paths.d",
    "profile",
    "protocols",
    "services",
    "shells",
    "ssl",
    "zprofile",
    "zshrc",
)
_SYSTEM = (
    "/bin",
    "/sbin",
    *(f"/usr/{name}" for name in ("bin", "sbin", "lib", "libexec", "share", "standalone", "X11")),
    "/System/Library",
    "/System/Cryptexes",
    "/System/Volumes/Preboot/Cryptexes",
    "/Library/Apple",
    "/Library/Developer",
    "/Library/Frameworks",
    "/Library/Java",
    "/Library/Application Support/ClaudeCode",  # rules an administrator sets for Claude Code
    "/Library/Managed Preferences/com.anthropic.claudecode.plist",
    "/Library/Preferences/com.apple.dt.Xcode.plist",  # whether its license was accepted
    "/Applications/Xcode.app",
    "/Applications/Xcode-beta.app",
    "/nix/store",
    *(
        f"{root}/{name}"
        for root in ("/opt/homebrew", "/usr/local", "/opt/local")
        for name in _TOOLS
    ),
    *(f"{root}/etc/{name}" for root in ("/opt/homebrew", "/usr/local") for name in _SETTINGS),
    "/usr/local/go",
    # What doesn't exist is looked up by the name as given, so these need both names.
    *(f"{root}/{name}" for root in ("/private/etc", "/etc") for name in _ETC),
    "/private/var/db/dyld",
    "/private/var/db/timezone",
    "/private/var/db/xcode_select_link",
    "/private/var/select",
    "/var/select",
    "/var/db/xcode_select_link",
)
_LOOK = "file-read-metadata file-test-existence"
_READ = "file-read* file-test-existence"
_DEVICES = ("null", "zero", "random", "urandom", "tty", "stdin", "stdout", "stderr", "dtracehelper")
# Services of macOS that a program may talk to. Not on the list: the Keychain, the clipboard, other
# apps, name lookup, preferences.
_SERVICES = (
    "com.apple.system.opendirectoryd.libinfo",  # user names
    "com.apple.system.opendirectoryd.membership",
    "com.apple.system.notification_center",
    "com.apple.system.logger",
    "com.apple.logd",
    "com.apple.bsd.dirhelper",
)
# Facts about the machine. Not on the list: other processes (kern.proc), network addresses.
_FACTS = (
    "hw.",
    "machdep.cpu.",
    "machdep.ptrauth_enabled",
    "vm.",
    "security.mac.lockdown_mode_state",
)
# `(deny default)` leaves these open (macOS 27.2). The first tells whether a file exists.
_ALSO_DENIED = (
    "file-test-existence",
    "iokit-open-service",
    "mach-bootstrap",
    "mach-cross-domain-lookup",
    "darwin-notification-post",
    "necp-client-open",
    "system-memorystatus-control",
    "system-necp-client-action",
    "system-privilege",
)
_KERNEL = (
    "argmax",
    "boottime",
    "clockrate",
    "hostname",
    "iossupportversion",
    "maxfiles",
    "maxfilesperproc",
    "maxproc",
    "maxprocperuid",
    "ngroups",
    "osproductversion",
    "osrelease",
    "ostype",
    "osvariant_status",
    "osversion",
    "secure_kernel",
    "tcsm_available",
    "tcsm_enable",
    "usrstack64",
    "version",
    "willshutdown",
)


@dataclass(frozen=True)
class Kept:
    """What can't be changed in the writable directories."""

    paths: tuple[Path, ...] = ()  # with everything below
    patterns: tuple[str, ...] = ()  # regular expressions for the whole path
    pinned: tuple[Path, ...] = ()  # can't be created, moved or removed; what is inside may change
    pinned_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class Rules:
    read: Sequence[Path]
    write: Sequence[Path]
    kept: Kept = field(default_factory=Kept)
    ports: Sequence[int] = ()  # on this Mac; the only way out


def literal(path: Path | str) -> str:
    text = str(path)
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError("a control character in a path")
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def any_case(name: str) -> str:
    """A regular expression for `name` in any letter case: git finds `.GIT` on a Mac's disk too."""
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else _one(c) for c in name)


def below(root: Path) -> str:
    """The start of a regular expression for paths in `root`. Characters that are hard to write in
    one match any text: a rule that protects a little too much is fine."""
    parts = re.findall(r"[ -~]|[^ -~]+", str(root))
    return "^" + "".join(c if c.isalnum() and c.isascii() else _one(c) for c in parts) + "/"


def _one(char: str) -> str:
    if char in "/_-":
        return char
    return "[^/]+" if char in '"\\^[]' or not char.isascii() or len(char) > 1 else f"[{char}]"


def _filters(kind: str, values: Iterable[object]) -> str:
    return " ".join(f"({kind} {literal(str(v))})" for v in values)


def _rule(action: str, operations: str, filters: str) -> list[str]:
    return [f"({action} {operations} {filters})"] if filters else []


def _regexes(patterns: Iterable[str]) -> str:
    return " ".join(f'(regex #"{p}")' for p in patterns)


def profile(rules: Rules, terminal: str | None = None) -> str:
    """`terminal` is the one the program gets, already open."""
    if terminal is not None and not re.fullmatch(r"/dev/ttys[0-9]+", terminal):
        raise ValueError("not the name of a terminal")
    readable = [*_SYSTEM, *rules.read, *rules.write]
    above = {p for path in readable for p in Path(path).parents}
    kept = rules.kept
    lines = [
        "(version 1)",
        "(deny default)",
        # The line above doesn't cover everything. Without these two, a program can read the
        # arguments and environment variables of others, and this Mac's serial number.
        "(deny process-info*)",
        "(deny iokit-open* iokit-get-properties iokit-set-properties nvram*)",
        # gethostuuid, the hardware's ID; getfsstat, the names of connected disks.
        "(deny syscall-unix (syscall-number 142 18 347 426))",
        *(f"(if (defined? '{name}) (deny {name}))" for name in _ALSO_DENIED),
        # What is outside looks as if it weren't there. Programs search many places and go on after
        # this answer; after "not permitted" npm, for one, gives up.
        f"(deny {_READ} (with errno ENOENT))",
        "(allow process-info* signal (target same-sandbox))",
        "(allow process-exec process-fork)",
        "(allow dynamic-code-generation)",
        f"(allow sysctl-read {_filters('sysctl-name-prefix', _FACTS)} "
        f"{_filters('sysctl-name', (f'kern.{name}' for name in _KERNEL))})",
        *_rule("allow", "mach-lookup", _filters("global-name", _SERVICES)),
        # Python's multiprocessing; the system's own notifications.
        '(allow ipc-posix-sem ipc-posix-shm* (ipc-posix-name-regex #"^/(mp|psm)[-_]"))',
        '(allow ipc-posix-shm-read* (ipc-posix-name "apple.shm.notification_center"))',
        # Files. A directory above an open one can be looked at, not listed.
        *_rule("allow", _LOOK, _filters("literal", sorted(map(str, above)))),
        f'(allow {_READ} (literal "/"))',  # names only; the system doesn't start programs without
        *_rule("allow", _READ, _filters("subpath", _SYSTEM)),
        *_rule("allow", _READ, _filters("subpath", [*rules.read, *rules.write])),
        *_rule("allow", _READ, _filters("literal", (f"/dev/{d}" for d in _DEVICES))),
        f'(allow {_READ} (literal "/dev") (subpath "/dev/fd"))',
        f'(allow {_LOOK} (literal "/var") (literal "/tmp") (literal "/etc"))',
        '(allow file-write-data file-ioctl (literal "/dev/null") (literal "/dev/zero")'
        ' (literal "/dev/tty") (literal "/dev/dtracehelper") (subpath "/dev/fd"))',
        *_rule("allow", "file-write*", _filters("subpath", rules.write)),
        *_rule("deny", "file-write*", _filters("subpath", kept.paths)),
        *_rule("deny", "file-write*", _regexes(kept.patterns)),
        *_rule(
            "deny",
            "file-write-create file-write-unlink",
            f"{_filters('literal', kept.pinned)} {_regexes(kept.pinned_patterns)}".strip(),
        ),
        *_rule(
            "allow",
            "network-outbound",
            " ".join(f'(remote ip "localhost:{p}")' for p in rules.ports),
        ),
    ]
    if terminal is not None:
        # Its size and modes. No rule opens it by name: after the session, macOS gives the name to
        # your next window.
        lines.append(f"(allow file-ioctl (literal {literal(terminal)}))")
    return "\n".join(lines) + "\n"


def command(rules: Rules, terminal: str | None, inner: Sequence[str]) -> list[str]:
    return ["/usr/bin/sandbox-exec", "-p", profile(rules, terminal), "--", *inner]
