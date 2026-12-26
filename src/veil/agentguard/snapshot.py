"""Snapshots of the working tree, so work an agent loses can be brought back.

A snapshot is a commit on no branch, under `refs/veil/snapshots/<worktree>/<time>`. It holds the
tracked files as they are on disk and the untracked ones git doesn't ignore. It is built with a
temporary index: the real index, HEAD, the branches and the files are never touched.

Taken by the hooks at each prompt and before a risky command; nothing is written when the tree
is the same as in the last one. The newest `KEEP` are kept per worktree. A normal `git push` does
not send them (`--mirror` would).

Not in a snapshot: ignored files, untracked files over `MAX_FILE_BYTES`, files inside other
repositories, veil's own secrets, stashes and branches.
"""

import hashlib
import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from veil import ui
from veil.agentguard.config import is_protected_secret_path
from veil.errors import VeilError
from veil.exitcodes import ExitCode

ROOT = "refs/veil/snapshots"
KEEP = 50
MAX_FILE_BYTES = 50 * 1024 * 1024
_TIMEOUT = 20
_GIT = shutil.which("git") or "git"
_SAFE = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0")
_WHO = {
    "GIT_AUTHOR_NAME": "veil",
    "GIT_AUTHOR_EMAIL": "veil@localhost",
    "GIT_COMMITTER_NAME": "veil",
    "GIT_COMMITTER_EMAIL": "veil@localhost",
}


class SnapshotError(VeilError):
    """No snapshot could be taken or read. The message holds no path and no git output."""

    exit_code = ExitCode.FINDINGS


class NotARepository(SnapshotError):
    pass


@dataclass(frozen=True, slots=True)
class Snapshot:
    ref: str
    commit: str
    tree: str
    taken: str  # UTC, ISO 8601
    reason: str
    skipped: int = 0  # untracked files left out (too large, another repository, a secret)

    @property
    def id(self) -> str:
        return self.commit[:10]


def _git(
    cwd: Path, *args: str, env: dict[str, str] | None = None, data: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        return subprocess.run(  # noqa: S603 - fixed git command, arguments as a list
            [_GIT, *_SAFE, "--no-pager", "--literal-pathspecs", *args],
            cwd=cwd,
            env=base | {"GIT_TERMINAL_PROMPT": "0"} | (env or {}),
            input=data if data is not None else b"",
            capture_output=True,
            check=False,
            timeout=_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise SnapshotError("git took too long") from None
    except OSError:
        raise SnapshotError("git can't be run") from None


def _out(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    done = _git(cwd, *args, env=env)
    if done.returncode != 0:
        raise SnapshotError(f"git {args[0]} failed")
    return os.fsdecode(done.stdout).rstrip("\n")


def _top(cwd: Path) -> Path:
    try:
        done = _git(cwd, "rev-parse", "--show-toplevel")
    except SnapshotError:
        if cwd.is_dir():
            raise
        raise NotARepository("not in a git repository") from None
    top = os.fsdecode(done.stdout).rstrip("\n")
    if done.returncode != 0 or not top:
        raise NotARepository("not in a git repository")
    return Path(top)


def _folder(top: Path) -> str:
    """Refs are shared by all worktrees of a repository; each gets its own folder. A hash: the
    path itself would end up in the repository."""
    return f"{ROOT}/{hashlib.sha256(os.fsencode(top)).hexdigest()[:12]}"


def _untracked(top: Path) -> tuple[list[str], int]:
    """Untracked, not ignored files to include, and how many are left out."""
    listed = _out(top, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    names, skipped = [], 0
    for name in filter(None, listed):
        try:
            size = (top / name).lstat().st_size
        except OSError:
            continue  # gone since it was listed
        too_big = size > MAX_FILE_BYTES
        if name.endswith("/") or too_big or is_protected_secret_path(name, top) is not None:
            skipped += 1
        else:
            names.append(name)
    return names, skipped


def take(cwd: Path, reason: str) -> Snapshot:
    """Snapshot the worktree `cwd` is in. The last one is returned if nothing changed since."""
    import tempfile  # here: the hook runs before every tool call and rarely needs it

    top = _top(cwd)
    names, skipped = _untracked(top)
    with tempfile.TemporaryDirectory(prefix="veil-snapshot-") as temp:
        index = Path(temp) / "index"
        real = top / _out(top, "rev-parse", "--git-path", "index")
        if real.exists():  # start from the real one: only files that changed are read again
            shutil.copyfile(real, index)
        env = {"GIT_INDEX_FILE": str(index)}
        _out(top, "add", "--update", env=env)
        if names:
            data = b"\0".join(map(os.fsencode, names))
            source = ("--pathspec-from-file=-", "--pathspec-file-nul")
            if _git(top, "add", *source, env=env, data=data).returncode != 0:
                raise SnapshotError("git add failed")
        tree = _out(top, "write-tree", env=env)
    known = _list(top)
    if known and known[0].tree == tree:
        return known[0]
    head = _git(top, "rev-parse", "--verify", "--quiet", "HEAD")
    parent = ("-p", os.fsdecode(head.stdout).strip()) if head.returncode == 0 else ()
    message = f"{reason}\n\nveil-skipped: {skipped}"
    commit = _out(top, "commit-tree", tree, *parent, "-m", message, env=_WHO)
    now = datetime.now(UTC)
    ref = f"{_folder(top)}/{now.strftime('%Y%m%dT%H%M%S%f')}"
    _out(top, "update-ref", "--no-deref", ref, commit)
    for old in known[KEEP - 1 :]:
        _git(top, "update-ref", "--no-deref", "-d", old.ref, old.commit)
    return Snapshot(ref, commit, tree, now.isoformat(timespec="seconds"), reason, skipped)


def _list(top: Path) -> list[Snapshot]:
    form = "%(refname)%00%(objectname)%00%(tree)%00%(contents:subject)%00%(contents:body)%01"
    raw = _out(top, "for-each-ref", "--sort=-refname", f"--format={form}", _folder(top))
    found = []
    for record in raw.split("\x01"):
        fields = record.lstrip("\n").split("\0")
        if len(fields) != 5:
            continue
        ref, commit, tree, reason, body = fields
        try:
            taken = datetime.strptime(ref.rpartition("/")[2], "%Y%m%dT%H%M%S%f")
            skipped = int(body.partition("veil-skipped:")[2] or 0)
        except ValueError:
            continue  # not one of ours
        when = taken.replace(tzinfo=UTC).isoformat(timespec="seconds")
        found.append(Snapshot(ref, commit, tree, when, reason, skipped))
    return found


def _pick(top: Path, wanted: str) -> Snapshot:
    hits = [s for s in _list(top) if len(wanted) >= 4 and s.commit.startswith(wanted.lower())]
    if len(hits) != 1:
        raise SnapshotError(
            "no such snapshot; `veil agent-guard snapshots` lists them"
            if not hits
            else "more than one snapshot starts like that; give more of the id"
        )
    return hits[0]


# ── commands ─────────────────────────────────────────────────────────────────


def run_list(cwd: Path) -> int:
    known = _list(_top(cwd))
    if not known:
        ui.out("no snapshots yet: the hooks take one at each prompt")
    for s in known:
        when = datetime.fromisoformat(s.taken).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        left_out = f"  ({s.skipped} files left out)" if s.skipped else ""
        ui.out(f"{s.id}  {when}  {s.reason}{left_out}")
    return int(ExitCode.OK)


def run_diff(cwd: Path, wanted: str, *, patch: bool = False) -> int:
    """What changed from the snapshot to now."""
    top = _top(cwd)
    then = _pick(top, wanted)
    now = take(top, "before a comparison")
    how = "--patch" if patch else "--stat"
    text = _out(top, "diff", "--no-ext-diff", "--no-textconv", how, then.tree, now.tree)
    ui.out(text or "nothing changed since that snapshot")
    return int(ExitCode.OK)


def run_restore(cwd: Path, wanted: str, paths: list[str]) -> int:
    """Write files back as they were. Files made since then stay, and the state before the
    restore is a snapshot too, so a restore can be undone."""
    top = _top(cwd)
    then = _pick(top, wanted)
    now = take(top, "before a restore")
    where, wanted_paths = (cwd, paths) if paths else (top, ["."])
    listed = _out(
        where, "diff", "--name-only", "--no-renames", "--diff-filter=d", "-z",
        now.tree, then.tree, "--", *wanted_paths,
    )  # fmt: skip
    count = len([name for name in listed.split("\0") if name])
    if not count:
        ui.out("nothing to restore: those files are as they were")
        return int(ExitCode.OK)
    source = f"--source={then.commit}"
    _out(where, "restore", source, "--worktree", "--overlay", "--", *wanted_paths)
    ui.out(f"restored {count} file{'s' * (count != 1)} from {then.id}")
    ui.out(f"to undo: veil agent-guard snapshots restore {now.id}")
    return int(ExitCode.OK)
