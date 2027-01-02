"""The proxy's history store on disk: one SQLite file, every value encrypted (design #70 §7).

It does what `contracts.MemoryHistory` does, and survives restarts. The stored texts are real or
linkable, so a reader of the file must learn nothing from it and must not be able to test a guess.

**What is in the file.** A random 32-byte secret, stored age-encrypted to the identity's recipient.
Every other row is `(key, value, day)`:

- key: HMAC-SHA256 with the secret over a length-prefixed encoding of the kind of row, the scope,
  the position and the text (or tool id). Without the secret a key cannot be checked against a
  guess, and it carries no plain scope, id or digest.
- value: age-encrypted, one value per blob. Inside it the key is repeated (so a value moved to
  another row is caught), then the length and zero padding to a size bucket (so the blob length
  says little about the text). A text that came out of translation unchanged is stored like any
  other, so rows don't show which texts held nothing.
- day: the day the row was last used, as a number of days. The only plain thing in the file.

**Forks.** `--fork-session` starts a new session id, so a new scope. The API makes each thinking
signature and tool_use id once, so the response side notes which conversation produced each one
(`remember_origin`), and a request that repeats one reads that conversation's records too
(`inherit`). A conversation that only looks like another (same words, no such mark) shares
nothing with it. These notes are `sent` rows like any other: keyed and encrypted.

All four kinds of rows share one table, so the file does not show how many of each there are.

**Safety.** Any unreadable, corrupt, foreign or undecryptable file raises a VeilError; an existing
file is never replaced by a fresh one, and a decrypt failure is never "not found". The file is
created whole (temp file, then rename), 0600 in a 0700 directory. Journal mode is DELETE: the
journal is a private file of the same mode, deleted at each commit (SQLite's exclusive locking mode
would leave it behind), and it holds only what the file holds. Errors say what failed, never a path
or a value.

**Several proxies at once.** Each `veil claude` has its own proxy, and they share this file. SQLite
locks each transaction; a separate lock file (flock) covers opening, where the file is created and
cleaned up. The cache is per process. It can only be behind for a conversation that is open in two
processes, and then each one keeps repeating what it sent itself.

**Durability.** `commit()` writes everything pending in one transaction with synchronous=FULL (the
journal and the file are fsynced; a crash leaves the old state or the new one). Not F_FULLFSYNC:
that costs milliseconds per commit on macOS, against a 50 ms budget for the first token, and what
it would protect against (power loss losing the last commit) costs a remembered translation, not a
leak. Writes that were never committed are dropped by `close()`.

**Speed.** age encrypts or decrypts 300 small values in about 45 ms, so values are not batched.
Reads go through a byte-bounded LRU cache of decoded values, then the file. Pending writes are in
memory and visible to reads. A read of a row last used on an earlier day queues one update of its
day, written with the next commit: at most one write per row per day.
"""

import contextlib
import errno
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from pathlib import Path

from veil.crypto import age
from veil.errors import Busy, DecryptFailed, StorageError
from veil.fsutil import check_private_file, ensure_private_dir, flock_exclusive, fsync_dir
from veil.proxy.contracts import History, Json

KEEP_DAYS = 30
FORMAT_VERSION = 1
APPLICATION_ID = 0x56454C48  # "VELH"
CACHE_BYTES = 64 << 20
OPEN_WAIT_SECONDS = 10.0  # for another proxy that is opening the file

_WHAT = "the history store"
_SECRET_LABEL = b"veil history secret v1\0"
_SECRET_ROW = 1
_SIDE_FILES = ("-journal", "-wal", "-shm")
_DAY = 86400
_KEY_BYTES = 32
_PAD_MIN = 256
_PAD_STEP = 1 << 16
_ENTRY_OVERHEAD = 96  # rough cost of a cache entry beyond its bytes

_SCHEMA = (
    "CREATE TABLE m (k INTEGER PRIMARY KEY, v BLOB NOT NULL)",
    "CREATE TABLE h (k BLOB PRIMARY KEY, v BLOB NOT NULL, d INTEGER NOT NULL) WITHOUT ROWID",
)
_PRAGMAS = (
    "PRAGMA journal_mode=DELETE",
    "PRAGMA synchronous=FULL",
    "PRAGMA secure_delete=ON",
    "PRAGMA temp_store=MEMORY",
    "PRAGMA trusted_schema=OFF",
    "PRAGMA cell_size_check=ON",
)


class StoredHistory:
    """`contracts.History` backed by an encrypted SQLite file."""

    def __init__(
        self,
        path: Path,
        identity: age.Identity,
        *,
        now: Callable[[], float] = time.time,
        cache_bytes: int = CACHE_BYTES,
    ) -> None:
        self._now = now
        self._identity = identity
        self._cache_limit = cache_bytes
        self._lock = threading.RLock()
        self._stack = contextlib.ExitStack()
        self._con: sqlite3.Connection | None = None
        self._secret = b""
        self._pending: dict[bytes, bytes] = {}
        self._touch: set[bytes] = set()
        self._cache: OrderedDict[bytes, tuple[bytes | None, int]] = OrderedDict()
        self._cache_used = 0
        try:
            self._open(Path(path))
        except BaseException:
            self._pending.clear()
            self._stack.close()
            self._con = None
            raise

    def __repr__(self) -> str:
        return f"StoredHistory({'closed' if self._con is None else 'open'})"

    def __enter__(self) -> "StoredHistory":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # ── History ───────────────────────────────────────────────────────────────

    def sent(self, scope: str, text: str) -> str | None:
        with self._lock:
            raw = self._read(self._key(b"sent", scope, text))
            return None if raw is None else _text(raw)

    def remember_sent(self, scope: str, text: str, sent: str) -> None:
        with self._lock:
            key = self._key(b"sent", scope, text)
            if self._read(key) is None:  # the first translation stays
                self._pending[key] = _raw(sent)

    def original_text(self, scope: str, position: bytes, restored: str) -> str | None:
        with self._lock:
            text = restored.strip()
            raw = self._read(self._key(b"text", scope, position, text))
            if raw is not None:
                return _text(raw)
            known = self._originals(self._key(b"bytext", scope, text))
            return known[0] if len(known) == 1 else None

    def remember_text(self, scope: str, position: bytes, restored: str, original: str) -> None:
        with self._lock:
            text = restored.strip()
            self._pending[self._key(b"text", scope, position, text)] = _raw(original)
            by_text = self._key(b"bytext", scope, text)
            known = self._originals(by_text)
            if original not in known:
                self._pending[by_text] = json.dumps([*known, original]).encode("ascii")

    def original_input(self, scope: str, tool_use_id: str) -> Json | None:
        with self._lock:
            raw = self._read(self._key(b"input", scope, tool_use_id))
            return None if raw is None else json.loads(raw.decode("ascii"))

    def remember_input(self, scope: str, tool_use_id: str, original: Json) -> None:
        with self._lock:
            self._pending[self._key(b"input", scope, tool_use_id)] = json.dumps(original).encode(
                "ascii"
            )

    def commit(self) -> None:
        """Write everything pending in one transaction. On failure the pending writes stay."""
        with self._lock:
            con = self._live()
            if not self._pending and not self._touch:
                return
            day = self._day()
            rows = [(key, self._seal(key, data), day) for key, data in self._pending.items()]
            touches = [(day, key, day) for key in self._touch]
            self._transaction(
                con,
                (
                    ("INSERT OR REPLACE INTO h (k, v, d) VALUES (?, ?, ?)", rows),
                    ("UPDATE h SET d = ? WHERE k = ? AND d < ?", touches),
                ),
            )
            for key, data in self._pending.items():
                self._cache_put(key, data, day)
            self._pending.clear()
            self._touch.clear()

    # ── Housekeeping ──────────────────────────────────────────────────────────

    def purge(self) -> int:
        """Delete rows unused for more than KEEP_DAYS days; returns how many. Rows read since
        their last day update are kept: their update goes in the same transaction. Pending
        writes are not committed."""
        with self._lock:
            con = self._live()
            day = self._day()
            touches = [(day, key, day) for key in self._touch]
            deleted = self._transaction(
                con,
                (
                    ("UPDATE h SET d = ? WHERE k = ? AND d < ?", touches),
                    ("DELETE FROM h WHERE d < ?", [(day - KEEP_DAYS,)]),
                ),
            )
            self._touch.clear()
            self._cache.clear()
            self._cache_used = 0
            return deleted

    def close(self) -> None:
        """Release the file. Writes that were not committed are dropped."""
        with self._lock:
            self._pending.clear()
            self._touch.clear()
            self._cache.clear()
            self._cache_used = 0
            self._secret = b""
            self._con = None
            self._stack.close()

    # ── Opening ───────────────────────────────────────────────────────────────

    def _open(self, path: Path) -> None:
        with _io_errors():
            ensure_private_dir(path.parent, "the history directory")
        with _opening(path):
            self._open_locked(path)

    def _open_locked(self, path: Path) -> None:
        with _io_errors():
            _remove_stale_inits(path)
            if os.path.lexists(path):
                check_private_file(path, _WHAT)
            else:
                _create(path, self._identity)
            for suffix in _SIDE_FILES:
                side = path.with_name(path.name + suffix)
                try:
                    if os.path.lexists(side):
                        check_private_file(side, f"a side file of {_WHAT}")
                except StorageError:
                    if os.path.lexists(side):  # otherwise another proxy finished its commit
                        raise
        with _io_errors():
            con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
            self._stack.callback(con.close)
            for pragma in _PRAGMAS:
                row = con.execute(pragma).fetchone()
                if pragma == "PRAGMA journal_mode=DELETE" and row != ("delete",):
                    raise StorageError(f"{_WHAT} cannot use a rollback journal")
            _verify(con)
        self._secret = _load_secret(con, self._identity)
        self._con = con
        self.purge()

    # ── Rows ──────────────────────────────────────────────────────────────────

    def _live(self) -> sqlite3.Connection:
        if self._con is None:
            raise StorageError(f"{_WHAT} is closed")
        return self._con

    def _day(self) -> int:
        return int(self._now() // _DAY)

    def _key(self, kind: bytes, *fields: str | bytes) -> bytes:
        """The lookup key: unambiguous (every field length-prefixed) and keyed."""
        mac = hmac.new(self._secret, digestmod=hashlib.sha256)
        for field in (kind, *fields):
            part = _raw(field) if isinstance(field, str) else bytes(field)
            mac.update(len(part).to_bytes(8, "big"))
            mac.update(part)
        return mac.digest()

    def _seal(self, key: bytes, data: bytes) -> bytes:
        framed = key + len(data).to_bytes(8, "big") + data
        return age.encrypt(
            framed + bytes(_padded(len(framed)) - len(framed)), self._identity.recipient
        )

    def _unseal(self, key: bytes, blob: object) -> bytes:
        if not isinstance(blob, bytes):
            raise StorageError(f"{_WHAT} holds a value of the wrong type")
        framed = age.decrypt(blob, self._identity)
        size = int.from_bytes(framed[_KEY_BYTES : _KEY_BYTES + 8], "big")
        end = _KEY_BYTES + 8 + size
        padding = framed[end:]
        if (
            framed[:_KEY_BYTES] != key
            or len(framed) < _KEY_BYTES + 8
            or len(framed) != _padded(end)
            or padding.count(0) != len(padding)
        ):
            raise DecryptFailed(f"a value in {_WHAT} failed its integrity check")
        return framed[_KEY_BYTES + 8 : end]

    def _read(self, key: bytes) -> bytes | None:
        """A value: pending first, then the cache, then the file. Never guesses."""
        pending = self._pending.get(key)
        if pending is not None:
            return pending
        con = self._live()
        day = self._day()
        cached = self._cache.get(key)
        if cached is not None:
            self._cache.move_to_end(key)
            data, used = cached
            if data is not None and used < day:
                self._touch.add(key)
                self._cache[key] = (data, day)
            return data
        with _io_errors():
            row = con.execute("SELECT v, d FROM h WHERE k = ?", (key,)).fetchone()
        if row is None:
            self._cache_put(key, None, day)
            return None
        data = self._unseal(key, row[0])
        used = row[1] if isinstance(row[1], int) else 0
        if used < day:
            self._touch.add(key)
        self._cache_put(key, data, day)
        return data

    def _originals(self, key: bytes) -> list[str]:
        raw = self._read(key)
        if raw is None:
            return []
        known = json.loads(raw.decode("ascii"))
        if not isinstance(known, list) or not all(isinstance(item, str) for item in known):
            raise DecryptFailed(f"a value in {_WHAT} failed its integrity check")
        return known

    def _cache_put(self, key: bytes, data: bytes | None, day: int) -> None:
        old = self._cache.pop(key, None)
        if old is not None:
            self._cache_used -= _cost(key, old[0])
        cost = _cost(key, data)
        if cost > self._cache_limit:
            return
        self._cache[key] = (data, day)
        self._cache_used += cost
        while self._cache_used > self._cache_limit:
            old_key, (old_data, _) = self._cache.popitem(last=False)
            self._cache_used -= _cost(old_key, old_data)

    def _transaction(
        self, con: sqlite3.Connection, steps: tuple[tuple[str, list[tuple]], ...]
    ) -> int:
        """Run the statements in one transaction; returns the rows changed by the last one. The
        transaction is rolled back on any failure."""
        changed = 0
        try:
            with _io_errors():
                if con.in_transaction:
                    con.execute("ROLLBACK")
                con.execute("BEGIN IMMEDIATE")
                for sql, rows in steps:
                    if rows:
                        changed = con.executemany(sql, rows).rowcount
                con.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                if con.in_transaction:
                    con.execute("ROLLBACK")
            raise
        return changed


# ── Forked conversations ──────────────────────────────────────────────────────

_ORIGINS = "\0origin"  # no session's scope: one header value can't hold a NUL
_MARKS = {"thinking": "signature", "redacted_thinking": "data", "tool_use": "id"}


def _mark(block: object) -> str | None:
    """What the API made once and only once for this block of the model's."""
    if not isinstance(block, dict) or not isinstance(block.get("type"), str):
        return None
    kind = block["type"]
    value = block.get(_MARKS.get(kind, ""))
    return f"{kind}:{value}" if isinstance(value, str) and value else None


def remember_origin(history: History, scope: str, block: object) -> None:
    """Note that the conversation `scope` produced this response block."""
    if mark := _mark(block):
        history.remember_sent(_ORIGINS, mark, scope)  # the first one stays


def inherit(history: History, scope: str, body: object) -> History:
    """`history` for a request of `scope`: when `body` repeats blocks another conversation
    produced (it was forked from it), that one's records answer what `scope` doesn't know."""
    messages = body.get("messages") if isinstance(body, dict) else None
    parents: dict[str, None] = {}  # ordered: the latest block's first
    for message in reversed(messages if isinstance(messages, list) else []):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        content = message.get("content")
        for block in reversed(content if isinstance(content, list) else []):
            mark = _mark(block)
            origin = history.sent(_ORIGINS, mark) if mark else None
            if origin is not None and origin != scope:
                parents[origin] = None
    return _Forked(history, scope, tuple(parents)) if parents else history


class _Forked:
    """`contracts.History` of a forked conversation. What is found in a parent is copied, so the
    fork keeps it after compaction has removed the blocks that led there."""

    def __init__(self, history: History, scope: str, parents: tuple[str, ...]) -> None:
        self._history = history
        self._scope = scope
        self._parents = parents

    def __repr__(self) -> str:
        return f"_Forked(parents={len(self._parents)})"

    def _in_parents(self, scope: str, find: Callable[[str], object]) -> object:
        base, sep, rest = scope.partition("\0")  # a scope may carry a kind of row
        if base != self._scope:
            return None
        found = (find(parent + sep + rest) for parent in self._parents)
        return next((value for value in found if value is not None), None)

    def sent(self, scope: str, text: str) -> str | None:
        value = self._history.sent(scope, text)
        if value is None:
            value = self._in_parents(scope, lambda s: self._history.sent(s, text))
            if value is not None:
                self._history.remember_sent(scope, text, value)
        return value

    def remember_sent(self, scope: str, text: str, sent: str) -> None:
        self._history.remember_sent(scope, text, sent)

    def original_text(self, scope: str, position: bytes, restored: str) -> str | None:
        value = self._history.original_text(scope, position, restored)
        if value is None:
            value = self._in_parents(
                scope, lambda s: self._history.original_text(s, position, restored)
            )
            if value is not None:
                self._history.remember_text(scope, position, restored, value)
        return value

    def remember_text(self, scope: str, position: bytes, restored: str, original: str) -> None:
        self._history.remember_text(scope, position, restored, original)

    def original_input(self, scope: str, tool_use_id: str) -> Json | None:
        value = self._history.original_input(scope, tool_use_id)
        if value is None:
            value = self._in_parents(scope, lambda s: self._history.original_input(s, tool_use_id))
            if value is not None:
                self._history.remember_input(scope, tool_use_id, value)
        return value

    def remember_input(self, scope: str, tool_use_id: str, original: Json) -> None:
        self._history.remember_input(scope, tool_use_id, original)

    def commit(self) -> None:
        self._history.commit()


# ── Creating and checking the file ────────────────────────────────────────────


def _create(path: Path, identity: age.Identity) -> None:
    """Build a complete store beside `path`, then rename it into place: the path is never an
    empty or half-made file."""
    temp = path.with_name(f".{path.name}.init-{secrets.token_hex(4)}")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    os.close(fd)
    try:
        con = sqlite3.connect(temp, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode=DELETE")
            con.execute("PRAGMA synchronous=FULL")
            con.execute("BEGIN IMMEDIATE")
            con.execute(f"PRAGMA application_id={APPLICATION_ID}")
            con.execute(f"PRAGMA user_version={FORMAT_VERSION}")
            for statement in _SCHEMA:
                con.execute(statement)
            blob = age.encrypt(_SECRET_LABEL + secrets.token_bytes(32), identity.recipient)
            con.execute("INSERT INTO m (k, v) VALUES (?, ?)", (_SECRET_ROW, blob))
            con.execute("COMMIT")
        finally:
            con.close()
        temp.rename(path)
        fsync_dir(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


@contextlib.contextmanager
def _opening(path: Path) -> Iterator[None]:
    """One process opens the file at a time; the others wait their turn."""
    lock = path.with_name(path.name + ".lock")
    give_up = time.monotonic() + OPEN_WAIT_SECONDS
    with contextlib.ExitStack() as stack:
        while True:
            try:
                stack.enter_context(flock_exclusive(lock, _WHAT))
                break
            except Busy:
                if time.monotonic() >= give_up:
                    raise
                time.sleep(0.05)
        yield


def _remove_stale_inits(path: Path) -> None:
    """Temp files of a creation that was interrupted. They hold nothing but the encrypted
    secret, and the caller holds the lock."""
    prefix = f".{path.name}.init-"
    for entry in path.parent.iterdir():
        if entry.name.startswith(prefix):
            with contextlib.suppress(OSError):
                entry.unlink()


def _verify(con: sqlite3.Connection) -> None:
    """Refuse a file that is not one of ours: foreign, newer, corrupt."""
    if con.execute("PRAGMA application_id").fetchone() != (APPLICATION_ID,):
        raise StorageError(f"{_WHAT} is not a veil history file (foreign or damaged)")
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version != FORMAT_VERSION:
        raise StorageError(
            f"{_WHAT} has format version {version}; this veil reads {FORMAT_VERSION}"
        )
    objects = {tuple(row) for row in con.execute("SELECT type, name FROM sqlite_master")}
    if objects != {("table", "m"), ("table", "h")}:
        raise StorageError(f"{_WHAT} does not have the expected layout")
    if con.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise StorageError(f"{_WHAT} is corrupt")


def _load_secret(con: sqlite3.Connection, identity: age.Identity) -> bytes:
    with _io_errors():
        row = con.execute("SELECT v FROM m WHERE k = ?", (_SECRET_ROW,)).fetchone()
    if row is None or not isinstance(row[0], bytes):
        raise StorageError(f"{_WHAT} has no secret (damaged)")
    plain = age.decrypt(row[0], identity)
    if not plain.startswith(_SECRET_LABEL) or len(plain) != len(_SECRET_LABEL) + 32:
        raise DecryptFailed(f"the secret in {_WHAT} is damaged")
    return plain[len(_SECRET_LABEL) :]


# ── Small helpers ─────────────────────────────────────────────────────────────


def _raw(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")  # JSON strings may hold lone surrogates


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogatepass")


def _padded(size: int) -> int:
    """The size a value of `size` bytes is padded to: powers of two up to 64 KiB, then steps of
    64 KiB."""
    bucket = _PAD_MIN
    while bucket < size and bucket < _PAD_STEP:
        bucket <<= 1
    if bucket < size:
        bucket = -(-size // _PAD_STEP) * _PAD_STEP
    return bucket


def _cost(key: bytes, data: bytes | None) -> int:
    return len(key) + (0 if data is None else len(data)) + _ENTRY_OVERHEAD


@contextlib.contextmanager
def _io_errors():
    """SQLite and OS errors become StorageError with a fixed message (the cause is chained,
    never printed)."""
    try:
        yield
    except sqlite3.Error as exc:
        if getattr(exc, "sqlite_errorcode", None) == 13:  # SQLITE_FULL
            raise StorageError(f"not enough disk space to write {_WHAT}; nothing was lost") from exc
        raise StorageError(f"{_WHAT} cannot be read or written (unreadable or corrupt)") from exc
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise StorageError(f"not enough disk space to write {_WHAT}; nothing was lost") from exc
        raise StorageError(f"could not access {_WHAT} (I/O error)") from exc
