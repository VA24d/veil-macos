"""proxy/history.py: the encrypted history store behaves like MemoryHistory, survives restarts,
refuses damaged or foreign files, and leaves no plaintext on disk."""

import copy
import os
import sqlite3
import stat
import tempfile
import time
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from veil.crypto import age
from veil.errors import Busy, DecryptFailed, StorageError, UnsafeEnvironment, VeilError
from veil.fsutil import flock_exclusive
from veil.proxy import history as history_mod
from veil.proxy.contracts import MemoryHistory
from veil.proxy.history import KEEP_DAYS, StoredHistory, inherit, remember_origin

IDENTITY = age.generate_identity()
OTHER = age.generate_identity()
DAY = 86400.0
GREASE = 128  # age pads its header with a random-length stanza

SCOPES = ["scope-A", "scope-B"]
# a small domain, so that operations collide often
TEXTS = ["Thanks, Doe.", "Thanks, Smith.", "नमस्ते Doe", "", "  padded  ", "e\u0301"]
POSITIONS = [b"", b"\x01" * 32]
IDS = ["toolu_01", "toolu_02"]
INPUTS = [{"file_path": "/home/alexs/a.tex"}, {"n": 1, "xs": [1.5, None, "é"]}, "plain", [], 0]


class Clock:
    def __init__(self, day: float = 20000.0) -> None:
        self.t = day * DAY + 1234.0

    def __call__(self) -> float:
        return self.t

    def advance(self, days: float) -> None:
        self.t += days * DAY


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def path(tmp_path) -> Path:
    return tmp_path / "hist" / "history.db"


@pytest.fixture
def store(path, clock):
    with StoredHistory(path, IDENTITY, now=clock) as opened:
        yield opened


def reopen(path: Path, clock: Clock, identity: age.Identity = IDENTITY) -> StoredHistory:
    return StoredHistory(path, identity, now=clock)


def disk_files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.iterdir() if p.is_file())


# ── The oracle: StoredHistory == MemoryHistory ────────────────────────────────

_scope = st.sampled_from(SCOPES)
_text = st.sampled_from(TEXTS)
_pos = st.sampled_from(POSITIONS)
_operation = st.one_of(
    st.tuples(st.just("remember_sent"), _scope, _text, _text),
    st.tuples(st.just("sent"), _scope, _text),
    st.tuples(st.just("remember_text"), _scope, _pos, _text, _text),
    st.tuples(st.just("original_text"), _scope, _pos, _text),
    st.tuples(st.just("remember_input"), _scope, st.sampled_from(IDS), st.sampled_from(INPUTS)),
    st.tuples(st.just("original_input"), _scope, st.sampled_from(IDS)),
    st.tuples(st.just("commit")),
    st.tuples(st.just("reopen")),
    st.tuples(st.just("purge")),
)


@pytest.fixture(scope="module")
def workdir(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("oracle")


@settings(max_examples=150)
@given(operations=st.lists(_operation, min_size=20, max_size=80))
def test_behaves_like_memory_history(workdir, operations):
    clock = Clock()
    with tempfile.TemporaryDirectory(dir=workdir) as scratch:
        file = Path(scratch) / "history.db"
        oracle = MemoryHistory()
        durable = copy.deepcopy(oracle)  # what a reopen must show: the state at the last commit
        stored = reopen(file, clock)
        try:
            for name, *args in operations:
                if name == "commit":
                    stored.commit()
                    durable = copy.deepcopy(oracle)
                elif name == "reopen":
                    stored.close()  # uncommitted writes are dropped
                    oracle = copy.deepcopy(durable)
                    stored = reopen(file, clock)
                elif name == "purge":
                    assert stored.purge() == 0  # the clock never moves
                else:
                    assert getattr(stored, name)(*args) == getattr(oracle, name)(*args)
            # whatever is left must agree on every possible read
            for scope in SCOPES:
                for text in TEXTS:
                    assert stored.sent(scope, text) == oracle.sent(scope, text)
                    for pos in POSITIONS:
                        assert stored.original_text(scope, pos, text) == oracle.original_text(
                            scope, pos, text
                        )
                for tool_id in IDS:
                    assert stored.original_input(scope, tool_id) == oracle.original_input(
                        scope, tool_id
                    )
        finally:
            stored.close()


# ── Basics ────────────────────────────────────────────────────────────────────


def test_round_trip_across_a_reopen(path, clock):
    with reopen(path, clock) as first:
        first.remember_sent("s", "Jane Doe", "Alex Smith")
        first.remember_text("s", b"\x07" * 32, "Thanks, Doe.", "Thanks, Smith.")
        first.remember_input("s", "toolu_01", {"file_path": "/home/alexs/x"})
        first.commit()
    with reopen(path, clock) as second:
        assert second.sent("s", "Jane Doe") == "Alex Smith"
        assert second.original_text("s", b"\x07" * 32, "Thanks, Doe.") == "Thanks, Smith."
        assert second.original_input("s", "toolu_01") == {"file_path": "/home/alexs/x"}
        assert second.sent("other-scope", "Jane Doe") is None


def test_pending_writes_are_visible_but_not_durable_before_commit(path, clock):
    with reopen(path, clock) as first:
        first.remember_sent("s", "a", "b")
        assert first.sent("s", "a") == "b"
    with reopen(path, clock) as second:
        assert second.sent("s", "a") is None


def test_the_first_translation_stays(store):
    store.remember_sent("s", "a", "first")
    store.commit()
    store.remember_sent("s", "a", "second")
    assert store.sent("s", "a") == "first"


def test_text_lookup_by_text_alone_needs_a_single_original(store):
    store.remember_text("s", b"p1", "Thanks, Doe.", "Thanks, Smith.")
    assert store.original_text("s", b"unknown", "Thanks, Doe.") == "Thanks, Smith."
    store.remember_text("s", b"p2", "Thanks, Doe.", "Thanks, Doe.")
    assert store.original_text("s", b"unknown", "Thanks, Doe.") is None
    assert store.original_text("s", b"p1", "Thanks, Doe.") == "Thanks, Smith."


def test_strings_with_lone_surrogates_round_trip(path, clock):
    odd = "a\ud800b"
    with reopen(path, clock) as first:
        first.remember_sent("s\udc00", odd, odd + "!")
        first.commit()
    with reopen(path, clock) as second:
        assert second.sent("s\udc00", odd) == odd + "!"


def test_unserializable_input_is_refused_like_the_oracle(store):
    with pytest.raises(TypeError):
        store.remember_input("s", "toolu_01", {"x": object()})
    assert store.original_input("s", "toolu_01") is None


def test_use_after_close_is_an_error_and_close_is_idempotent(path, clock):
    opened = reopen(path, clock)
    opened.close()
    opened.close()
    with pytest.raises(StorageError):
        opened.commit()
    with pytest.raises(StorageError):
        opened.sent("s", "a")
    reopen(path, clock).close()  # the lock was released


def test_repr_has_no_value_or_path(store, path):
    store.remember_sent("scope-Z", "Jane Doe", "Alex Smith")
    shown = repr(store) + str(store)
    for secret in ("scope-Z", "Jane", "Alex", str(path.parent)):
        assert secret not in shown


# ── Wrong key, damage, foreign files ──────────────────────────────────────────


def seeded(path: Path, clock: Clock) -> None:
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "Jane Doe", "Alex Smith")
        opened.commit()


def test_wrong_identity_is_refused_and_the_file_is_untouched(path, clock):
    seeded(path, clock)
    before = path.read_bytes()
    with pytest.raises(DecryptFailed):
        reopen(path, clock, OTHER)
    assert path.read_bytes() == before


@pytest.mark.parametrize("keep", [0, 100, 4096, 8192, 0.5])
def test_truncated_file_is_refused_not_replaced(path, clock, keep):
    seeded(path, clock)
    data = path.read_bytes()
    cut = int(len(data) * keep) if isinstance(keep, float) else keep
    path.write_bytes(data[:cut])
    with pytest.raises(VeilError):
        reopen(path, clock)
    assert path.read_bytes() == data[:cut]


@pytest.mark.parametrize(
    "junk",
    [b"", b"not a database at all" * 50, os.urandom(8192), b"SQLite format 3\0" + b"\xff" * 4096],
)
def test_overwritten_file_is_refused_not_replaced(path, clock, junk):
    seeded(path, clock)
    path.write_bytes(junk)
    with pytest.raises(VeilError):
        reopen(path, clock)
    assert path.read_bytes() == junk


def test_a_foreign_sqlite_database_is_refused(path, clock):
    path.parent.mkdir(mode=0o700)
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE notes (a TEXT)")
    con.execute("INSERT INTO notes VALUES ('keep me')")
    con.commit()
    con.close()
    path.chmod(0o600)
    before = path.read_bytes()
    with pytest.raises(StorageError):
        reopen(path, clock)
    assert path.read_bytes() == before


def tamper(path: Path, sql: str, params: tuple = ()) -> None:
    con = sqlite3.connect(path)
    con.execute(sql, params)
    con.commit()
    con.close()


def test_unknown_format_version_is_refused(path, clock):
    seeded(path, clock)
    tamper(path, "PRAGMA user_version = 2")
    with pytest.raises(StorageError, match="format version 2"):
        reopen(path, clock)


def test_extra_schema_objects_are_refused(path, clock):
    seeded(path, clock)
    tamper(path, "CREATE TABLE extra (x)")
    with pytest.raises(StorageError):
        reopen(path, clock)


def test_a_flipped_byte_in_a_value_is_an_error_not_a_miss(path, clock):
    seeded(path, clock)
    con = sqlite3.connect(path)
    key, blob = con.execute("SELECT k, v FROM h").fetchone()
    bad = bytearray(blob)
    bad[-5] ^= 0xFF
    con.execute("UPDATE h SET v = ? WHERE k = ?", (bytes(bad), key))
    con.commit()
    con.close()
    with reopen(path, clock) as opened, pytest.raises(DecryptFailed):
        opened.sent("s", "Jane Doe")


def test_a_value_moved_to_another_row_is_caught(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "one", "ONE")
        opened.remember_sent("s", "two", "TWO")
        opened.commit()
    con = sqlite3.connect(path)
    (k1, v1), (k2, v2) = con.execute("SELECT k, v FROM h ORDER BY k").fetchall()
    con.execute("UPDATE h SET v = ? WHERE k = ?", (v2, k1))
    con.execute("UPDATE h SET v = ? WHERE k = ?", (v1, k2))
    con.commit()
    con.close()
    with reopen(path, clock) as opened:
        for text in ("one", "two"):
            with pytest.raises(DecryptFailed):
                opened.sent("s", text)


def test_a_value_of_the_wrong_type_is_refused(path, clock):
    seeded(path, clock)
    tamper(path, "UPDATE h SET v = 'text'")
    with reopen(path, clock) as opened, pytest.raises(StorageError):
        opened.sent("s", "Jane Doe")


def test_a_missing_secret_is_refused(path, clock):
    seeded(path, clock)
    tamper(path, "DELETE FROM m")
    with pytest.raises(StorageError):
        reopen(path, clock)


# ── Files and permissions ─────────────────────────────────────────────────────


def mode(p: Path) -> int:
    return stat.S_IMODE(p.lstat().st_mode)


def test_file_and_directory_are_private(path, clock):
    path.parent.mkdir(mode=0o755)
    with reopen(path, clock):
        pass
    assert mode(path) == 0o600
    assert mode(path.parent) == 0o700
    assert mode(path.with_name(path.name + ".lock")) == 0o600
    assert [p.name for p in disk_files(path.parent)] == ["history.db", "history.db.lock"]


def test_a_loose_file_is_tightened(path, clock):
    seeded(path, clock)
    path.chmod(0o644)
    with reopen(path, clock) as opened:
        assert opened.sent("s", "Jane Doe") == "Alex Smith"
    assert mode(path) == 0o600


def test_a_symlinked_file_is_refused(path, clock):
    seeded(path, clock)
    target = path.with_name("real.db")
    path.rename(target)
    path.symlink_to(target)
    with pytest.raises(UnsafeEnvironment):
        reopen(path, clock)


def test_a_symlinked_directory_is_refused(tmp_path, clock):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(UnsafeEnvironment):
        reopen(tmp_path / "link" / "history.db", clock)
    assert list(real.iterdir()) == []


def test_a_symlinked_side_file_is_refused(path, clock):
    seeded(path, clock)
    path.with_name(path.name + "-journal").symlink_to(path.parent / "elsewhere")
    with pytest.raises(UnsafeEnvironment):
        reopen(path, clock)


def test_a_loose_side_file_is_tightened(path, clock):
    seeded(path, clock)
    wal = path.with_name(path.name + "-wal")
    wal.write_bytes(b"")
    wal.chmod(0o644)
    reopen(path, clock).close()
    assert mode(wal) == 0o600


def test_stale_init_files_are_removed(path, clock):
    seeded(path, clock)
    stale = path.with_name(".history.db.init-deadbeef")
    stale.write_bytes(b"x")
    reopen(path, clock).close()
    assert not stale.exists()


def test_two_stores_open_at_once_and_both_commit(path, clock):
    with reopen(path, clock) as one, reopen(path, clock) as two:
        one.remember_sent("scope-A", "from one", "sent one")
        one.commit()
        two.remember_sent("scope-B", "from two", "sent two")
        two.commit()
        assert one.sent("scope-B", "from two") == "sent two"
        assert two.sent("scope-A", "from one") == "sent one"
    with reopen(path, clock) as after:
        assert after.sent("scope-A", "from one") == "sent one"
        assert after.sent("scope-B", "from two") == "sent two"


def opening_lock(path: Path):
    """What another proxy holds while it opens the file (flock is per open file, so this will do)."""
    return flock_exclusive(path.with_name(path.name + ".lock"), "the history store")


def test_opening_waits_for_another_opener(path, clock, monkeypatch):
    seeded(path, clock)
    held = opening_lock(path)
    held.__enter__()
    waits = []

    def release(_seconds):
        waits.append(1)
        held.__exit__(None, None, None)

    monkeypatch.setattr(history_mod.time, "sleep", release)
    reopen(path, clock).close()
    assert waits == [1]


def test_opening_gives_up_as_busy_after_the_wait(path, clock, monkeypatch):
    seeded(path, clock)
    monkeypatch.setattr(history_mod, "OPEN_WAIT_SECONDS", 0.2)
    with opening_lock(path):
        started = time.monotonic()
        with pytest.raises(Busy):
            reopen(path, clock)
        assert time.monotonic() - started >= 0.2
    reopen(path, clock).close()


def test_a_failed_open_releases_the_lock(path, clock):
    seeded(path, clock)
    with pytest.raises(DecryptFailed):
        reopen(path, clock, OTHER)
    reopen(path, clock).close()


# ── Purge ─────────────────────────────────────────────────────────────────────


def test_purge_deletes_rows_unused_for_more_than_thirty_days(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "old", "OLD")
        opened.commit()
        clock.advance(10)
        opened.remember_sent("s", "mid", "MID")
        opened.commit()
        clock.advance(KEEP_DAYS - 10)  # "old" is exactly 30 days unused: kept
        assert opened.purge() == 0
        clock.advance(1)
        assert opened.purge() == 1  # 31 days
        assert opened.sent("s", "old") is None
        assert opened.sent("s", "mid") == "MID"


def test_purge_runs_when_the_store_is_opened(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "old", "OLD")
        opened.commit()
    clock.advance(KEEP_DAYS + 2)
    with reopen(path, clock) as opened:
        assert opened.sent("s", "old") is None
        assert opened.purge() == 0


def test_a_read_refreshes_the_row_once_per_day(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "used", "USED")
        opened.remember_sent("s", "idle", "IDLE")
        opened.commit()
        clock.advance(KEEP_DAYS - 1)
        assert opened.sent("s", "used") == "USED"  # day-stale row: one update is queued
        opened.commit()
        clock.advance(5)
        assert opened.purge() == 1  # "idle" is 34 days old, "used" 5
        assert opened.sent("s", "used") == "USED"
        assert opened.sent("s", "idle") is None


def test_rows_read_but_not_yet_committed_survive_a_purge(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "used", "USED")
        opened.commit()
        clock.advance(KEEP_DAYS)
        assert opened.sent("s", "used") == "USED"
        clock.advance(1)  # now stale by the day count, but read a moment ago
        assert opened.sent("s", "used") == "USED"
        assert opened.purge() == 0  # the queued refresh goes in with the purge
        assert opened.sent("s", "used") == "USED"


def test_reads_do_not_write_more_than_once_per_row_per_day(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "a", "A")
        opened.commit()
        clock.advance(2)
        for _ in range(50):
            assert opened.sent("s", "a") == "A"
        assert len(opened._touch) == 1


def test_the_file_shows_only_a_coarse_date(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "a", "A")
        opened.commit()
    con = sqlite3.connect(path)
    (days,) = {d for (d,) in con.execute("SELECT d FROM h")}
    con.close()
    assert days == int(clock() // DAY)


# ── Failures ──────────────────────────────────────────────────────────────────


def fill(store: StoredHistory, n: int = 20) -> None:
    for i in range(n):
        store.remember_sent("s", f"text-{i}" * 30, f"sent-{i}" * 30)


def test_a_full_disk_keeps_the_pending_writes_and_a_retry_works(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "kept", "KEPT")
        opened.commit()
        pages = opened._con.execute("PRAGMA page_count").fetchone()[0]
        opened._con.execute(f"PRAGMA max_page_count={pages}")  # the file may not grow
        fill(opened)
        with pytest.raises(StorageError, match="disk space"):
            opened.commit()
        assert opened.sent("s", "text-3" * 30) == "sent-3" * 30  # still pending, still visible
        opened._con.execute("PRAGMA max_page_count=100000")
        opened.commit()
    with reopen(path, clock) as opened:
        assert opened.sent("s", "text-3" * 30) == "sent-3" * 30
        assert opened.sent("s", "kept") == "KEPT"


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_an_unwritable_directory_fails_the_commit_and_a_retry_works(path, clock):
    with reopen(path, clock) as opened:
        fill(opened, 3)
        path.parent.chmod(0o500)
        try:
            with pytest.raises(StorageError):
                opened.commit()
        finally:
            path.parent.chmod(0o700)
        assert opened.sent("s", "text-1" * 30) == "sent-1" * 30
        opened.commit()
    with reopen(path, clock) as opened:
        assert opened.sent("s", "text-1" * 30) == "sent-1" * 30


def test_an_encryption_failure_keeps_the_pending_writes(store, monkeypatch):
    store.remember_sent("s", "a", "A")
    real = age.encrypt

    def boom(*_args):
        raise DecryptFailed("could not encrypt: the public key is not usable")

    monkeypatch.setattr(history_mod.age, "encrypt", boom)
    with pytest.raises(DecryptFailed):
        store.commit()
    monkeypatch.setattr(history_mod.age, "encrypt", real)
    store.commit()
    assert store.sent("s", "a") == "A"


def test_a_failed_commit_leaves_the_old_state_for_the_next_reader(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "kept", "KEPT")
        opened.commit()
        pages = opened._con.execute("PRAGMA page_count").fetchone()[0]
        opened._con.execute(f"PRAGMA max_page_count={pages}")
        fill(opened)
        with pytest.raises(StorageError):
            opened.commit()
    with reopen(path, clock) as opened:
        assert opened.sent("s", "kept") == "KEPT"
        assert opened.sent("s", "text-3" * 30) is None


# ── Nothing readable on disk ──────────────────────────────────────────────────


class Spy:
    """Looks at the directory just before COMMIT, when a journal exists: name, mode, bytes."""

    def __init__(self, con, directory: Path, seen: list[tuple[str, int, bytes]]):
        self._con, self._dir, self._seen = con, directory, seen

    def __getattr__(self, name):
        return getattr(self._con, name)

    def execute(self, sql, *args):
        if sql == "COMMIT":
            self._seen.extend((p.name, mode(p), p.read_bytes()) for p in disk_files(self._dir))
        return self._con.execute(sql, *args)


def forms(text: str) -> list[bytes]:
    return [text.encode("utf-8"), text.encode("unicode_escape"), text.encode("utf-16-le")]


def test_no_plaintext_scope_id_or_value_reaches_any_file(path, clock):
    scope = "session-9f3c1b7a-UNIQUE"
    real, fake = "Jane Doe resumé-UNIQUE", "Alex Smith resumé-UNIQUE"
    same = "nothing-to-change-UNIQUE"
    restored, original = "Thanks, Doe-UNIQUE.", "Thanks, Smith-UNIQUE."
    tool_id = "toolu_UNIQUE_0123456789"
    tool_input = {"file_path": "/home/alexs/UNIQUE/thesis.tex"}
    position = bytes(range(7, 39))
    secrets_on_disk = [
        scope,
        real,
        fake,
        same,
        restored,
        original,
        tool_id,
        "UNIQUE/thesis.tex",
        "Thanks, ",
        "Doe-UNIQUE",
        "Smith-UNIQUE",
        "Jane Doe",
        "Alex Smith",
        "session-9f3c",
    ]  # fmt: skip - no short words: three letters turn up in random bytes by chance
    seen: list[tuple[str, int, bytes]] = []
    leaks: list[tuple[str, str]] = []

    def scan(files: list[tuple[str, int, bytes]]) -> None:
        for name, _mode, blob in files:
            leaks.extend((name, s) for s in secrets_on_disk for f in forms(s) if f in blob)
            if position in blob:
                leaks.append((name, "position"))

    def now_on_disk() -> list[tuple[str, int, bytes]]:
        return [(p.name, mode(p), p.read_bytes()) for p in disk_files(path.parent)]

    with reopen(path, clock) as opened:
        opened.remember_sent(scope, real, fake)
        opened.remember_sent(scope, same, same)
        opened.remember_text(scope, position, restored, original)
        opened.remember_input(scope, tool_id, tool_input)
        for i in range(30):  # enough pages that a journal has real content
            opened.remember_sent(scope, f"filler-{i}" * 200, f"other-{i}" * 200)
        real_con = opened._con
        opened._con = Spy(real_con, path.parent, seen)
        opened.commit()
        opened._con = real_con
        assert "history.db-journal" in {name for name, _, _ in seen}  # a journal was there
        assert all(m == 0o600 for _, m, _ in seen)
        scan(seen)
        scan(now_on_disk())
        assert opened.sent(scope, same) == same
        assert [n for n, _, _ in now_on_disk()] == ["history.db", "history.db.lock"]
    scan(now_on_disk())
    assert leaks == []


def test_a_text_that_held_nothing_is_stored_like_any_other(path, clock):
    with reopen(path, clock) as opened:
        opened.remember_sent("s", "unchanged", "unchanged")
        opened.remember_sent("s", "changed", "something else entirely")
        opened.commit()
    con = sqlite3.connect(path)
    sizes = [len(v) for (v,) in con.execute("SELECT v FROM h")]
    con.close()
    assert len(sizes) == 2
    assert abs(sizes[0] - sizes[1]) < GREASE  # same size bucket: nothing shows which held nothing


def test_value_sizes_are_bucketed(path, clock):
    with reopen(path, clock) as opened:
        for n in (1, 5, 40, 90):
            opened.remember_sent("s", f"t{n}", "y" * n)
        opened.commit()
    con = sqlite3.connect(path)
    sizes = [len(v) for (v,) in con.execute("SELECT v FROM h")]
    con.close()
    assert max(sizes) - min(sizes) < GREASE


def test_the_secret_differs_per_file_so_keys_do_not_match(tmp_path, clock):
    keys = []
    for name in ("a", "b"):
        file = tmp_path / name / "history.db"
        with reopen(file, clock) as opened:
            opened.remember_sent("s", "same text", "same sent")
            opened.commit()
        con = sqlite3.connect(file)
        keys.append(con.execute("SELECT k FROM h").fetchone()[0])
        con.close()
    assert keys[0] != keys[1]
    assert all(len(k) == 32 for k in keys)


# ── The cache ─────────────────────────────────────────────────────────────────


def test_the_cache_is_bounded_and_reads_fall_back_to_the_file(path, clock):
    with StoredHistory(path, IDENTITY, now=clock, cache_bytes=4000) as opened:
        for i in range(40):
            opened.remember_sent("s", f"t{i}", f"{i}" * 300)
        opened.commit()
        assert opened._cache_used <= 4000
        for i in range(40):
            assert opened.sent("s", f"t{i}") == f"{i}" * 300
            assert opened._cache_used <= 4000
        assert opened.sent("s", "missing") is None
        assert opened._cache_used <= 4000


def test_a_value_larger_than_the_cache_is_still_served(path, clock):
    with StoredHistory(path, IDENTITY, now=clock, cache_bytes=100) as opened:
        opened.remember_sent("s", "big", "z" * 5000)
        opened.commit()
        assert opened.sent("s", "big") == "z" * 5000
        assert opened._cache_used == 0


def test_large_values_round_trip(path, clock):
    big = "é" * 100_000
    with reopen(path, clock) as first:
        first.remember_sent("s", big, big + "!")
        first.commit()
    with reopen(path, clock) as second:
        assert second.sent("s", big) == big + "!"


def test_a_fork_finds_its_parents_records_in_the_stored_history(path, clock):
    block = {"type": "thinking", "thinking": "", "signature": "sig-1"}
    body = {"messages": [{"role": "assistant", "content": [block]}]}
    with StoredHistory(path, IDENTITY, now=clock) as store:
        remember_origin(store, "session:parent-marker", block)
        store.remember_sent("session:parent-marker", "Jane", "Alex")
        store.remember_input("session:parent-marker", "toolu_1", {"a": "Alex"})
        store.commit()
    for leaked in (b"parent-marker", b"sig-1", b"toolu_1"):
        assert leaked not in path.read_bytes()
    with reopen(path, clock) as store:
        forked = inherit(store, "session:fork", body)
        assert forked.sent("session:fork", "Jane") == "Alex"
        assert forked.original_input("session:fork", "toolu_1") == {"a": "Alex"}
        assert (
            inherit(store, "session:other", {"messages": []}).sent("session:other", "Jane") is None
        )
        forked.commit()
        assert store.sent("session:fork", "Jane") == "Alex"  # copied: survives compaction
