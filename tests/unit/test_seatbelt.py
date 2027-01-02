"""The rules for macOS's sandbox: their text, and on a Mac what they do. The live tests start only
small system programs, in directories of the test."""

import os
import pty
import re
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from veil import sandbox_keep, seatbelt
from veil.seatbelt import Kept, Rules


def _works() -> bool:
    """Not on Linux, and not when the tests themselves run in a sandbox."""
    if sys.platform != "darwin":
        return False
    command = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", "/usr/bin/true"]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


live = pytest.mark.skipif(not _works(), reason="needs macOS, outside a sandbox")


@pytest.mark.parametrize("name", [".git", ".a+b(c)|d$"])
def test_any_case_matches_the_name_and_nothing_else(name):
    pattern = f"^{seatbelt.any_case(name)}$"
    assert re.search(pattern, name.upper())
    assert not re.search(pattern, "x" + name[1:])


@pytest.mark.parametrize(
    "root", ["/a b/c", "/it's [x]*?", '/q"q', "/b\\b", "/Jané/ℵ", "/a.b", "/x^y(z)|$"]
)
def test_the_start_of_a_pattern_matches_any_root(root):
    pattern = seatbelt.below(Path(root))
    assert '"' not in pattern
    assert re.search(pattern + "x$", root + "/x")


def test_the_last_rules_are_the_ones_that_keep(tmp_path):
    text = seatbelt.profile(Rules(read=[], write=[tmp_path], kept=Kept(paths=(tmp_path / "k",))))
    assert text.index(f'(allow file-write* (subpath "{tmp_path}")') < text.index(
        f'(deny file-write* (subpath "{tmp_path}/k")'
    )


def test_no_port_no_network_rule():
    assert "network" not in seatbelt.profile(Rules(read=[], write=[]))


@pytest.mark.parametrize("name", ["/dev/tty", "/dev/ttys1)(allow default", "/dev/disk0", ""])
def test_only_a_terminal_is_taken_as_one(name):
    with pytest.raises(ValueError, match="terminal"):
        seatbelt.profile(Rules(read=[], write=[]), name)


def test_a_line_break_in_a_path_is_refused():
    with pytest.raises(ValueError, match="control character"):
        seatbelt.profile(Rules(read=[Path('/a\n(allow default)"')], write=[]))


@pytest.fixture
def project(tmp_path) -> Path:
    project = tmp_path.resolve() / 'app "é" [x]'
    project.mkdir()
    (project / "file").write_text("x")
    (tmp_path / "secret").write_text("SECRET")
    return project


def _run(project: Path, command: str, *, ports=(), repos=False, **options):
    kept = sandbox_keep.kept([project], None, repos_in=project if repos else None)
    rules = Rules(read=[], write=[project], kept=kept, ports=ports)
    return subprocess.run(
        seatbelt.command(rules, None, ["/bin/sh", "-c", command]),
        cwd=project,
        env={"PATH": "/usr/bin:/bin", "HOME": str(Path.home())},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        **options,
    )


@live
@pytest.mark.parametrize(
    "command",
    [
        "cat file && echo y > new && mkdir -p a/b && mv a c && rm -r c",
        "ln -s file link && cat link",
        "echo x > .gitignore",
        "sleep 0.1 & wait",
        "/bin/sh -c 'kill -0 $$'",
        "date && uname -a && id -un",
    ],
)
def test_ordinary_work_is_possible(project, command):
    done = _run(project, command)
    assert done.returncode == 0, done.stderr


@live
@pytest.mark.parametrize(
    "command",
    [
        "cat ../secret",
        "ls ..",
        "ln -s ../secret s && cat s",
        "ln ../secret s",
        "cp ../secret s",
        "echo x > ../made",
        "mv file ../made",
        "ls ~",
        "ls /Users",
        "ls /private/tmp",
        "ls /Volumes",
        "ls /Library/Keychains",
        "cat /etc/sudoers /etc/master.passwd",
        "mkdir .git",
        "mkdir -p x && mkdir x/.GIT",
        "mkdir x && mv x .git",
        "mkdir 'a\nb' && mkdir 'a\nb/.git'",
        "mkdir .claude",
        "mkdir x && mv x .Claude",
        "mkdir .vscode",
        "echo x > .mcp.json",
        'mv "$PWD" ../moved',
        "sudo -n true",
        "ps -A",
        "exec 3</dev/rdisk0",
    ],
)
def test_ways_out_are_closed(project, command):
    done = _run(project, command)
    assert done.returncode != 0
    assert "SECRET" not in done.stdout
    assert not (project.parent / "made").exists()


@live
@pytest.mark.parametrize(
    "command", ["cat {}", "ls -d {}", "test -e {}", "{}", "cd {}", "mkdir {}", "rm {}", "mv {} x"]
)
def test_what_exists_outside_looks_like_what_does_not(project, command):
    (project.parent / "here").mkdir()
    told = [_run(project, command.format(f"../{name}")) for name in ("here", "gone")]
    assert all(done.returncode for done in told)
    assert told[0].stderr.replace("here", "gone") == told[1].stderr


@live
def test_only_the_open_port_can_be_reached(project):
    with (
        socket.create_server(("127.0.0.1", 0)) as one,
        socket.create_server(("127.0.0.1", 0)) as two,
    ):
        for server, code in ((one, True), (two, False)):
            port = server.getsockname()[1]
            done = _run(project, f"nc -z -G 2 127.0.0.1 {port}", ports=[one.getsockname()[1]])
            assert (done.returncode == 0) is code


@live
def test_unix_sockets_outside_are_closed(project, tmp_path_factory):
    """Docker's socket would give away the whole machine."""
    path = Path(os.path.relpath(project.parent / "s"))
    with socket.socket(socket.AF_UNIX) as server:
        before = Path.cwd()
        os.chdir(project.parent)
        try:
            server.bind("s")
        finally:
            os.chdir(before)
        server.listen()
        assert path.exists()
        assert _run(project, "nc -U ../s </dev/null").returncode != 0


_ASK = """
import ctypes, sys
c = ctypes.CDLL(None)
size = ctypes.c_size_t(1 << 20)
found = ctypes.create_string_buffer(size.value)
if sys.argv[1] == "environment":
    name = (ctypes.c_int * 3)(1, 49, int(sys.argv[2]))
    sys.exit(c.sysctl(name, 3, found, ctypes.byref(size), None, 0) != 0)
if sys.argv[1] == "processes":
    sys.exit(c.proc_listallpids(found, 4096) <= 0)
if sys.argv[1] == "disks":
    sys.exit(c.getfsstat(None, 0, 2) <= 0)
sys.exit(c.gethostuuid(found, (ctypes.c_long * 2)(1, 0)) != 0)
"""


@live
@pytest.mark.parametrize("what", ["environment", "processes", "disks", "hardware"])
def test_nothing_about_other_programs_or_the_hardware(what):
    python = Path(sys.executable)
    rules = Rules(
        read=[Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve(), *python.parents[:2]],
        write=[],
    )
    ask = [str(python.resolve()), "-I", "-c", _ASK, what, str(os.getpid())]
    assert subprocess.run(ask, check=False).returncode == 0, "possible outside"
    inside = subprocess.run(
        seatbelt.command(rules, None, ask), cwd="/", capture_output=True, text=True, check=False
    )
    assert inside.returncode == 1, inside.stderr


@live
def test_a_terminal_can_be_controlled_but_not_opened():
    ends = [*pty.openpty(), *pty.openpty()]
    try:
        own, other = os.ttyname(ends[1]), os.ttyname(ends[3])
        for command, works in (
            ("stty size", True),
            (f"exec 3<{own}", False),
            (f"exec 3<{other}", False),
            (f"echo x >{other}", False),
        ):
            done = subprocess.run(
                seatbelt.command(Rules(read=[], write=[]), own, ["/bin/sh", "-c", command]),
                cwd="/",
                stdin=ends[1],
                capture_output=True,
                check=False,
            )
            assert (done.returncode == 0) is works, command
    finally:
        for end in ends:
            os.close(end)
