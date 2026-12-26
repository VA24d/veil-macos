"""Commands that are often right but can throw work away: ask the user first.

The hook blocks what an agent never needs (`git reset --hard`). The commands here have ordinary
uses, so they go through when nothing would be lost, and otherwise the user decides:

- git commands that drop uncommitted changes, stashes, branches or remote branches;
- `rm` of files git has no copy of. Build output and caches (`REGENERABLE`) are let through.
"""

import os
from dataclasses import dataclass
from pathlib import Path

from veil.agentguard.snapshot import SnapshotError, _git

REGENERABLE = frozenset(
    [
        "__pycache__", ".cache", ".mypy_cache", ".next", ".nox", ".parcel-cache",
        ".pytest_cache", ".ruff_cache", ".tox", ".turbo", ".venv", "DerivedData", "build",
        "coverage", "dist", "htmlcov", "node_modules", "target", "venv",
    ]
)  # fmt: skip
_REGENERABLE_ENDINGS = (".pyc", ".pyo", ".egg-info", ".o", ".log", ".tmp")


@dataclass(frozen=True, slots=True)
class Risk:
    rule_id: str
    what: str  # a fixed sentence, no path in it
    saved: bool = True  # whether a snapshot holds what would be lost
    ask: bool = True  # False: take the snapshot, don't ask


def _short(rest: list[str], letter: str) -> bool:
    return any(a.startswith("-") and not a.startswith("--") and letter in a[1:] for a in rest)


def _status(cwd: Path, paths: list[str], *extra: str) -> list[tuple[str, str]] | None:
    """(state, name) of what git reports under `paths`; None if this isn't a repository. Raises
    `SnapshotError` when git doesn't answer."""
    done = _git(
        cwd, "status", "--porcelain=v1", "-z", "--no-renames", *extra, "--", *(paths or ["."])
    )
    if done.returncode != 0:
        return None
    entries = os.fsdecode(done.stdout).split("\0")
    return [(e[:2], e[3:]) for e in entries if len(e) > 3]


def _dirty(cwd: Path, paths: list[str]) -> bool:
    try:
        return bool(_status(cwd, paths, "--untracked-files=no"))
    except SnapshotError:
        return True  # can't tell: ask


def git_risk(sub: str, rest: list[str], cwd: Path) -> Risk | None:
    words = [a for a in rest if not a.startswith("-")]
    force = "--force" in rest or _short(rest, "f")
    if sub in ("checkout", "restore", "switch"):
        return _discards(sub, rest, words, force, cwd)
    if sub == "stash" and words[:1] in (["drop"], ["clear"]):
        return Risk("git-stash-drop", "this deletes stashed work", saved=False)
    if sub == "branch" and (_short(rest, "D") or (force and ("--delete" in rest or "-d" in rest))):
        return Risk("git-branch-delete", "this deletes a branch even if not merged", saved=False)
    if sub == "worktree" and words[:1] == ["remove"] and force:
        return Risk("git-worktree-remove", "this deletes a worktree with its changes", saved=False)
    if (
        (sub == "reflog" and words[:1] in (["expire"], ["delete"]))
        or sub == "prune"
        or (sub == "gc" and any(a.startswith("--prune") for a in rest))
    ):
        return Risk("git-history-prune", "this deletes the way back to old commits", saved=False)
    if sub == "update-ref" and ("-d" in rest or "--stdin" in rest):
        return Risk("git-ref-delete", "this deletes git references", saved=False)
    if sub == "push" and (
        "--delete" in rest
        or "--mirror" in rest
        or "--prune" in rest
        or _short(rest, "d")
        or any(w.startswith(":") and len(w) > 1 for w in words)
    ):
        return Risk("git-push-delete", "this can delete branches on the remote", saved=False)
    return None


def _discards(sub: str, rest: list[str], words: list[str], force: bool, cwd: Path) -> Risk | None:
    """`checkout`, `restore`, `switch`: only a risk if there are changes to lose."""
    paths: list[str] | None = None  # None: no files are overwritten; []: any
    if sub == "restore":
        index_only = ("--staged" in rest or _short(rest, "S")) and not (
            "--worktree" in rest or _short(rest, "W")
        )
        if not index_only:
            paths = _restore_paths(rest)
    elif force or "--discard-changes" in rest:
        paths = []
    elif sub == "checkout":
        making = _short(rest, "b") or _short(rest, "B") or "--orphan" in rest
        if "--" in rest:
            paths = rest[rest.index("--") + 1 :] or None
        elif not making and len(words) > 1:
            paths = words[1:]
        elif words and not making and (cwd / words[0]).exists() and not _is_commit(words[0], cwd):
            paths = words
    if paths is None or not _dirty(cwd, paths):
        return None
    return Risk("git-discard-changes", "this throws away uncommitted changes")


def _restore_paths(rest: list[str]) -> list[str]:
    if "--" in rest:
        return rest[rest.index("--") + 1 :]
    skip, paths = False, []
    for arg in rest:
        if skip or arg.startswith("-"):
            skip = not skip and arg in ("-s", "--source")
            continue
        paths.append(arg)
    return paths


def _is_commit(name: str, cwd: Path) -> bool:
    try:
        done = _git(cwd, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
    except SnapshotError:
        return False
    return done.returncode == 0


def _regenerable(name: str) -> bool:
    parts = Path(name).parts
    return any(p in REGENERABLE or p.endswith(_REGENERABLE_ENDINGS) for p in parts)


def rm_risk(operands: list[str], cwd: Path, *, recursive: bool) -> Risk | None:
    """`rm` inside the project. The hook has already blocked what can't be judged by reading the
    command (a pattern, a variable, a `cd` before it) and `rm -rf` outside the project."""
    quiet: Risk | None = None
    for operand in operands:
        if _regenerable(operand):
            continue
        risk = _loses(cwd / Path(operand).expanduser(), cwd, recursive)
        if risk is not None and risk.ask:
            return risk
        quiet = quiet or risk
    return quiet


def _loses(path: Path, cwd: Path, recursive: bool) -> Risk | None:
    if path.is_symlink() or not path.exists():
        return None  # deleting a link leaves what it points to
    try:
        state = _status(cwd, [str(path)], "--ignored=matching", "--untracked-files=normal")
    except SnapshotError:
        state = None
    if state is None:
        if path.is_dir() and any(path.iterdir()):
            return Risk("rm-no-copy", "this deletes files git has no copy of", saved=False)
        return None
    left = [(kind, name) for kind, name in state if not _regenerable(name)]
    if any(kind == "!!" for kind, _ in left):
        what = "this deletes files that git ignores, so there is no copy"
        return Risk("rm-no-copy", what, saved=False)
    # " D" and friends: already gone from disk, nothing more to lose
    if any("D" not in kind for kind, _ in left):
        return Risk("rm-uncommitted", "this deletes work that isn't committed", ask=recursive)
    return None
