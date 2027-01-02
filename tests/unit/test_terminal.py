"""`terminal.Session`. The programs are small Python scripts. With a terminal, a helper process
runs the session inside a pseudo-terminal of the test, which plays the user."""

import contextlib
import fcntl
import json
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from pathlib import Path

import pytest

from veil import terminal

pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs POSIX terminals")

_SRC = str(Path(terminal.__file__).parents[1])


def _run(tmp_path: Path, script: str, **options) -> int:
    session = terminal.Session(
        lambda name: [sys.executable, "-c", script, str(name)],
        dict(os.environ),
        cwd=tmp_path,
        **options,
    )
    session.start()
    return session.wait()


@pytest.fixture
def piped(monkeypatch):
    monkeypatch.setattr(terminal, "interactive", lambda: False)


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("raise SystemExit(0)", 0),
        ("raise SystemExit(3)", 3),
        ("import os, signal; os.kill(os.getpid(), signal.SIGKILL)", 128 + signal.SIGKILL),
        ("import os, signal; os.kill(os.getpid(), signal.SIGTERM)", 128 + signal.SIGTERM),
    ],
)
def test_without_a_terminal_the_exit_code_comes_back(tmp_path, piped, script, expected):
    assert _run(tmp_path, script) == expected


def test_without_a_terminal_there_is_the_users_umask_and_no_controlling_terminal(tmp_path, piped):
    script = """
import json, os, sys
try:
    os.close(os.open("/dev/tty", os.O_RDWR))
    tty = True
except OSError:
    tty = False
open("made", "w").close()
open("seen", "w").write(json.dumps([sys.argv[1], tty, os.getsid(0) == os.getpid()]))
"""
    assert _run(tmp_path, script, umask=0o027) == 0
    assert json.loads((tmp_path / "seen").read_text()) == ["None", False, True]
    assert (tmp_path / "made").stat().st_mode & 0o777 == 0o640


def test_a_terminal_at_one_end_only_is_not_passed_on(tmp_path):
    """`veil claude -p … | cat`, run in a terminal: input and errors are still that terminal."""
    helper = """
import os, sys
from pathlib import Path
from veil import terminal
script = (
    "import os, sys; sys.stderr.write(repr([os.isatty(i) for i in range(3)])); "
    "sys.stderr.write(repr(sys.stdin.read())); print('out')"
)
session = terminal.Session(
    lambda name: [sys.executable, "-c", script], dict(os.environ), cwd=Path.cwd()
)
session.start()
raise SystemExit(session.wait())
"""
    master, slave = pty.openpty()
    try:
        done = subprocess.run(
            [sys.executable, "-c", helper],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": _SRC},
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=slave,
            timeout=20,
            check=False,
        )
        screen = os.read(master, 4096).decode()
    finally:
        os.close(master)
        os.close(slave)
    assert (done.returncode, done.stdout) == (0, b"out\n")
    assert screen == "[False, False, False]''"


def test_stop_ends_the_program(tmp_path, piped):
    session = terminal.Session(
        lambda _name: [sys.executable, "-c", "import signal; signal.pause()"],
        dict(os.environ),
        cwd=tmp_path,
    )
    session.start()
    session.stop()
    assert session.wait() == 128 + signal.SIGTERM


def test_waiting_before_starting_is_an_error(tmp_path):
    with pytest.raises(RuntimeError):
        terminal.Session(lambda _name: [], {}, cwd=tmp_path).wait()


_HELPER = """
import json, os, sys, termios
from pathlib import Path
from veil import terminal

def settings():
    found = termios.tcgetattr(0)
    found[3] &= ~getattr(termios, "PENDIN", 0)  # a state the system sets by itself
    return repr(found)

before = settings()
session = terminal.Session(
    lambda name: [sys.executable, "-c", sys.argv[1], name],
    dict(os.environ),
    cwd=Path.cwd(),
    columns=int(sys.argv[2]),
)
session.start()
code = session.wait()
Path("result").write_text(json.dumps({"code": code, "restored": settings() == before}))
"""


def _in_terminal(tmp_path: Path, script: str, *, columns: int = 0, typed: bytes = b""):
    """Run `script` through a Session in a terminal of 30 rows and 50 columns. `typed` is sent
    once the script has printed `ready`. Returns the helper's result and what was on screen."""
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 50, 0, 0))
        helper = subprocess.Popen(
            [sys.executable, "-c", _HELPER, script, str(columns)],
            cwd=tmp_path,
            env={**os.environ, "PYTHONPATH": _SRC},
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
        )
        screen = b""
        give_up = time.monotonic() + 20
        try:
            while True:
                ready, _, _ = select.select([master], [], [], 0.1)
                if ready:
                    screen += os.read(master, 4096)
                elif helper.poll() is not None:
                    break
                if typed and b"ready" in screen:
                    os.write(master, typed)
                    typed = b""
                assert time.monotonic() < give_up, "the session did not end"
        finally:
            if helper.poll() is None:
                helper.kill()
            helper.wait()
    finally:
        os.close(master)
        os.close(slave)
    assert helper.returncode == 0, screen.decode(errors="replace")
    return json.loads((tmp_path / "result").read_text()), screen


_ECHO = """
import os, sys, tty
tty.setraw(0)
os.write(1, b"ready\\n")
got = b""
while not got.endswith(b"\\r"):
    got += os.read(0, 100)
os.write(1, b"got " + got.hex().encode() + b" on " + os.ttyname(0).encode() + b" as "
    + sys.argv[1].encode())
raise SystemExit(5)
"""


def test_keys_and_output_pass_through_but_control_z_does_not(tmp_path):
    suspend = [b"\x1a", b"\x1b[122;5u", b"\x1b[122;5:3u", b"\x1b[27;5;122~"]
    typed = b"a" + b"".join(suspend) + "é\x03\x1b[A\r".encode()
    result, screen = _in_terminal(tmp_path, _ECHO, typed=typed)
    assert result == {"code": 5, "restored": True}
    words = screen.split(b"got ")[1].split()
    assert bytes.fromhex(words[0].decode()) == "aé\x03\x1b[A\r".encode()
    assert words[2] == words[4]  # its terminal is the one the command was told about


@pytest.mark.parametrize(("columns", "reported"), [(0, 50), (120, 120), (20, 50)])
def test_the_size_is_passed_on_with_a_least_width(tmp_path, columns, reported):
    script = "import os; print(*os.get_terminal_size(0))"
    result, screen = _in_terminal(tmp_path, script, columns=columns)
    assert result["code"] == 0
    assert f"{reported} 30".encode() in screen


def test_a_process_left_with_the_terminal_does_not_hold_up_the_end(tmp_path):
    script = """
import subprocess
left = subprocess.Popen(["sleep", "60"], start_new_session=True)  # holds all three streams
open("pid", "w").write(str(left.pid))
print("done", flush=True)
"""
    try:
        result, screen = _in_terminal(tmp_path, script)
        assert result == {"code": 0, "restored": True}
        assert b"done" in screen
        os.kill(int((tmp_path / "pid").read_text()), 0)  # still running: it was not waited for
    finally:
        with contextlib.suppress(OSError, ValueError):
            os.kill(int((tmp_path / "pid").read_text()), signal.SIGKILL)
