"""Says so when the translating proxy dies (#25).

A dead process can't raise its own alarm, so `veil proxy` starts this one and holds its stdin. A
wanted stop writes `STOPPED` first; a crash, a kill or a closed terminal just closes the pipe, and
the user gets a critical notification. Nothing here restarts the proxy or points anything at the
API: the session's requests fail until a person starts the proxy again.
"""

import contextlib
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from typing import BinaryIO

from veil import ui
from veil.clip import notify
from veil.clip.notify import Message, Notifier, Urgency

STOPPED = b"stopped"


def down_message(port: int) -> Message:
    return Message(
        "veil proxy isn't running",
        f"The Claude Code proxy on port {port} stopped: requests through it fail.\n"
        "Start `veil proxy` again. Don't remove ANTHROPIC_BASE_URL in that session: it would "
        "then send your real details.",
        Urgency.CRITICAL,
        icon="dialog-warning",
    )


def watch(pipe: BinaryIO, port: int, notifier: Notifier) -> None:
    """Wait for the pipe to close; anything but `STOPPED` means the proxy died."""
    if pipe.read() != STOPPED:
        notifier.notify(down_message(port))


def spawn(port: int) -> subprocess.Popen:
    # Its own session: a closed terminal or Control+C must not take the watchdog with the proxy.
    # -P: don't import `veil` from whatever directory the proxy was started in.
    return subprocess.Popen(  # noqa: S603 - our own interpreter and module
        [sys.executable, "-P", "-m", "veil.proxy.watchdog", str(port)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


@contextlib.contextmanager
def watched(port: int, *, spawn: Callable[[int], subprocess.Popen] = spawn) -> Iterator[None]:
    """Run the proxy inside this. Leaving normally or by Control+C is a wanted stop."""
    try:
        child = spawn(port)
    except OSError:
        ui.err("veil: warning: no notification will tell you if the proxy dies")
        yield
        return
    wanted = False
    try:
        yield
        wanted = True
    except KeyboardInterrupt:
        wanted = True
        raise
    finally:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            if wanted:
                child.stdin.write(STOPPED)
            child.stdin.close()
            # After a wanted stop it ends at once; otherwise it is busy notifying.
            child.wait(timeout=5)


def main() -> None:
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    watch(sys.stdin.buffer, int(sys.argv[1]), notify.detect())


if __name__ == "__main__":
    main()
