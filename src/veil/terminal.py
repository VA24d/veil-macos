"""Run a program in a terminal of its own and pass everything through.

`veil sandbox` and `veil claude` put a terminal made here between yours and Claude Code. The sandbox
opens only that one, so nothing in it can write to your terminal windows or read what you type
there. When the program ends, its terminal is gone. A process it left behind can't listen in on
your shell.

Without a terminal at both ends (a pipe, `-p` in a script) the program has no controlling terminal.
Files and pipes are passed on as they are. A stream that is a terminal is not: whoever holds one can
read what you type there, also after the program ends. Input becomes empty, output is copied.

What goes to your terminal passes `escapes.Filter` first.
"""

import contextlib
import errno
import fcntl
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import tty
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import IO

from veil.escapes import Filter

_CHUNK = 65536
# Control+Z, plain and in the two ways a terminal can spell it out. It is not passed on: Claude Code
# would stop itself and wait for `fg`, and the shell that knows `fg` is outside this terminal.
_SUSPEND = re.compile(rb"\x1a|\x1b\[122;(?:5|69|133|197)(?::[0-9]+)?u|\x1b\[27;5;122~")
_MAX_WAITING = 1 << 20  # typed or pasted text the program hasn't read yet


def interactive() -> bool:
    return os.isatty(0) and os.isatty(1)


class Session:
    """One program. `start` before any thread exists; then `wait` until it ends."""

    def __init__(
        self,
        command: Callable[[str | None], Sequence[str]],
        env: Mapping[str, str],
        *,
        cwd: Path,
        umask: int | None = None,
        columns: int = 0,
        seen: Callable[[bytes], None] | None = None,
    ) -> None:
        """`command` gets the name of the new terminal, or None without one. `columns` is the least
        width to report. `seen` gets a copy of the output."""
        self._command = command
        self._env = dict(env)
        self._cwd = cwd
        self._umask = -1 if umask is None else umask
        self._columns = columns
        self._seen = seen
        self._master: int | None = None
        self._child: subprocess.Popen | None = None
        self._copiers: list[threading.Thread] = []
        self._filter = Filter()

    def start(self) -> None:
        sys.stdout.flush()
        sys.stderr.flush()
        if not interactive():
            copied = [fd for fd in (1, 2) if os.isatty(fd)]
            self._child = subprocess.Popen(  # noqa: S603 - built by the caller
                list(self._command(None)),
                env=self._env,
                cwd=self._cwd,
                umask=self._umask,
                stdin=subprocess.DEVNULL if os.isatty(0) else None,
                stdout=subprocess.PIPE if 1 in copied else None,
                stderr=subprocess.PIPE if 2 in copied else None,
                start_new_session=True,
            )
            for fd in copied:
                stream = self._child.stdout if fd == 1 else self._child.stderr
                copier = threading.Thread(target=_copy, args=(stream, fd), daemon=True)
                copier.start()
                self._copiers.append(copier)
            return
        master, slave = pty.openpty()
        try:
            termios.tcsetattr(slave, termios.TCSANOW, termios.tcgetattr(0))
            self._resize(master)
            self._child = subprocess.Popen(  # noqa: S603 - built by the caller
                list(self._command(os.ttyname(slave))),
                env=self._env,
                cwd=self._cwd,
                umask=self._umask,
                stdin=slave,
                stdout=slave,
                stderr=slave if os.isatty(2) else None,
                start_new_session=True,
                # Runs in the child, as the leader of the new session.
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0),
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self._master = master

    def wait(self) -> int:
        """Until the program ends. Returns its exit code (128 + n after signal n)."""
        child = self._child
        if child is None:
            raise RuntimeError("not started")
        with self._signals(child):
            if self._master is None:
                code = child.wait()
                for copier in self._copiers:  # a process left behind can keep the pipe open
                    copier.join(timeout=1)
            else:
                try:
                    with _raw(0):
                        self._relay(self._master, child)
                finally:
                    os.close(self._master)  # the program loses its terminal if it still runs
                code = child.wait()
        return code if code >= 0 else 128 - code

    def stop(self) -> None:
        """End it from outside, when something else failed."""
        if self._child is not None:
            _send(self._child, signal.SIGTERM)

    def _resize(self, master: int) -> None:
        with contextlib.suppress(OSError):
            size = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8)
            rows, columns, x, y = struct.unpack("HHHH", size)
            size = struct.pack("HHHH", rows, max(columns, self._columns), x, y)
            fcntl.ioctl(master, termios.TIOCSWINSZ, size)

    @contextlib.contextmanager
    def _signals(self, child: subprocess.Popen) -> Iterator[None]:
        """Signals meant for the program go to it; a new window size goes to its terminal."""

        def forward(number: int, _frame: object) -> None:
            _send(child, number)

        handlers: dict[int, Callable] = {
            n: forward for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        }
        if self._master is not None:
            master = self._master
            handlers[signal.SIGWINCH] = lambda _n, _f: self._resize(master)
        before = {number: signal.signal(number, handler) for number, handler in handlers.items()}
        try:
            yield
        finally:
            for number, handler in before.items():
                signal.signal(number, handler)

    def _relay(self, master: int, child: subprocess.Popen) -> None:
        os.set_blocking(master, False)
        typed = b""
        listen = True
        # A process left behind can keep the terminal open, so its end isn't the program's end.
        while child.poll() is None:
            sources = [master, 0] if listen and len(typed) < _MAX_WAITING else [master]
            ready, writable, _ = select.select(sources, [master] if typed else [], [], 0.1)
            if 0 in ready:
                new = _read(0)
                listen = bool(new)
                typed += _SUSPEND.sub(b"", new)
            if writable or (typed and 0 in ready):
                with contextlib.suppress(BlockingIOError):
                    typed = typed[os.write(master, typed) :]
            if master in ready and not self._show(master):
                child.wait()
        while self._show(master):
            pass

    def _show(self, master: int) -> bool:
        data = _read(master)
        if not data:
            return False
        if self._seen is not None:
            self._seen(data)
        _write(1, self._filter.feed(data))
        return True


def _read(fd: int) -> bytes:
    """What there is; nothing at the end, or when the other side is gone."""
    try:
        return os.read(fd, _CHUNK)
    except BlockingIOError:
        return b""
    except OSError as exc:
        if exc.errno == errno.EIO:
            return b""
        raise


def _copy(stream: IO[bytes], fd: int) -> None:
    allowed = Filter()
    with contextlib.suppress(OSError):
        while data := os.read(stream.fileno(), _CHUNK):
            _write(fd, allowed.feed(data))


def _write(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _send(child: subprocess.Popen, number: int) -> None:
    """To the whole group: the program and the one that started the sandbox for it."""
    if child.poll() is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, number)


@contextlib.contextmanager
def _raw(fd: int) -> Iterator[None]:
    """Keys go through one by one, Control+C as well. Always put back. What is still unread is
    dropped: an answer of your terminal to the program must not end up in your shell."""
    before = termios.tcgetattr(fd)
    try:
        tty.setraw(fd, termios.TCSANOW)
        yield
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, before)
