"""What a command in the sandbox can't change, although it lies in a directory it can write.

Some files make other programs run something: git's config and hooks, Claude Code's settings, an
editor's tasks. Written in the sandbox, they would take effect outside, at your next `git status`.

git needs the most care. It runs commands from any config it finds (`core.fsmonitor`), and it finds
one through `.git`, `.git/commondir`, and each submodule listed in the index. So no new `.git` can
appear anywhere, and in an existing one only the data is writable. A directory can be renamed as a
whole, contents unseen, so this holds for the temporary directory too.

`srt` also refuses to move or replace a directory that holds a denied path. `PIN` uses that.
`srt/driver.mjs` adds one rule: no `.claude` entry can be created, moved or removed, at any depth.
"""

import fcntl
import os
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from veil.errors import UnsafeEnvironment, VeilError
from veil.exitcodes import ExitCode

PIN = ".veil-pin"  # never created; denying it keeps its directory where it is
_ACTS_OUTSIDE = (
    ".mcp.json",
    ".vscode",
    ".idea",
    ".cursor",
    ".husky",
    *(
        f".claude/{name}"
        for name in (
            "settings.json",
            "settings.local.json",
            "hooks",
            "skills",
            "plugins",
            "commands",
            "agents",
        )
    ),
)
_GIT_ACTS = ("config", "config.worktree", "hooks", "commondir", "gitdir", "modules", "worktrees")
_GIT_DATA = ("objects", "refs", "logs", "packed-refs", "packed-refs.lock", "packed-refs.new")
_MANY = 100
_WORKTREE_ACTS = ("commondir", "gitdir", "config.worktree")


@dataclass(frozen=True)
class Repo:
    """The project's repository, as git sees it before anything runs in the sandbox."""

    git_dir: Path
    common: Path
    kept: tuple[Path, ...] = ()  # core.hooksPath, and every config file it reads


def any_case(name: str) -> str:
    """A pattern for `name` in any letter case: git finds `.GIT` on a Mac's disk as well."""
    return "".join(f"[{c.lower()}{c.upper()}]" if c.isalpha() else c for c in name)


def real_path(path: Path) -> Path:
    """Without links, and spelled as on the disk: a Mac finds `.SSH` for `.ssh`, but rules and
    comparisons go by the exact name. What doesn't exist yet stays as it is written."""
    path = path.resolve()
    if not hasattr(fcntl, "F_GETPATH"):
        return path
    for existing in (path, *path.parents):
        try:
            fd = os.open(existing, os.O_EVTONLY | os.O_NONBLOCK)
        except OSError:
            continue
        try:
            spelled = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
        except OSError:
            continue
        finally:
            os.close(fd)
        return Path(os.fsdecode(spelled.partition(b"\0")[0])) / path.relative_to(existing)
    return path


def check_root(root: Path) -> None:
    """`srt` reads these characters as a pattern, and a rule for the directory would miss it."""
    if any(c in str(root) for c in "*?[]"):
        raise VeilError(
            "a directory with *, ?, [ or ] in its name can't be used with the sandbox",
            exit_code=ExitCode.USAGE,
        )


def find_repo(project: Path, git: str | None, env: Mapping[str, str]) -> Repo | None:
    """None without a repository. An answer that isn't clear stops the start."""
    if git is None:
        return None

    def ask(*arguments: str) -> tuple[int, list[str]]:
        try:
            done = subprocess.run(  # noqa: S603 - fixed arguments
                [git, *arguments],
                cwd=project,
                env=dict(env),
                capture_output=True,
                text=True,
                errors="surrogateescape",
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            raise UnsafeEnvironment("git did not answer, so its files can't be protected") from None
        return done.returncode, done.stdout.splitlines()

    code, found = ask(
        "rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-cdup"
    )
    if len(found) < 2:
        if code and not (project / ".git").exists():
            return None
        raise UnsafeEnvironment("git can't read this repository, so its files can't be protected")
    git_dir, common = (real_path(Path(line)) for line in found[:2])
    if git_dir != common and git_dir.parent != common / "worktrees":
        raise UnsafeEnvironment("this repository's .git directory has an unusual layout")
    top = real_path(project / (found[2] if len(found) > 2 else ""))
    kept = _config_files(top, ask, Path(env.get("HOME", "/")))
    _, hooks = ask("config", "--type=path", "--get", "core.hooksPath")
    if hooks and hooks[0]:
        kept.append(top / hooks[0])
    return Repo(git_dir, common, tuple(dict.fromkeys(_spellings(kept))))


def _spellings(found: Sequence[Path]) -> Iterator[Path]:
    """A link and what it leads to: neither may change."""
    for path in found:
        yield real_path(path.parent) / path.name
        yield real_path(path)


def _config_files(top: Path, ask: Callable, home: Path) -> list[Path]:
    """Every file git reads settings from here, or would read: `include.path` can name one that
    doesn't exist, and `includeIf` one that isn't used right now."""
    _, listed = ask("-C", str(top), "config", "--list", "--show-origin", "--name-only", "-z")
    fields = "\n".join(listed).split("\0")
    files = [top / f.removeprefix("file:") for f in fields[::2] if f.startswith("file:")]
    files = list(dict.fromkeys(files))
    for file in files:  # grows
        if len(files) > _MANY:
            raise UnsafeEnvironment("git's settings include too many files")
        query = ("--no-includes", "-z", "--get-regexp", r"^include(if\..*)?\.path$")
        _, found = ask("config", "--file", str(file), *query)
        for entry in "\n".join(found).split("\0"):
            _, _, named = entry.partition("\n")
            if not named:
                continue
            path = home / named[2:] if named.startswith("~/") else file.parent / named
            files += [p for p in (path, real_path(file).parent / named) if p not in files]
    return files


def links_in(root: Path) -> list[Path]:
    """Where links lead that lie in the protected places at the top of `root`. Skills are often
    links to another directory of the project."""
    found = []
    for name in _ACTS_OUTSIDE:
        waiting = [root / name]
        seen = set()
        while waiting:
            place = waiting.pop()
            target = real_path(place)
            if target in seen or root.is_relative_to(target):  # a link to the project itself
                continue
            seen.add(target)
            if target != place:
                found.append(target)
            for directory, below, files in os.walk(target):
                here = Path(directory)
                waiting += [here / n for n in (*below, *files) if (here / n).is_symlink()]
    return found


def writable_git(repo: Repo | None, project: Path) -> list[Path]:
    """What of the repository has to be opened in addition to the project."""
    if repo is None:
        return []
    if repo.git_dir != repo.common:  # a linked worktree: its own data, and the shared history
        return [repo.git_dir, *(repo.common / name for name in _GIT_DATA)]
    return [] if repo.common.is_relative_to(project) else [repo.common]


def denied(
    roots: Sequence[Path],
    repo: Repo | None,
    *,
    kept: Sequence[Path] = (),
    repos_in: Path | None = None,
) -> list[str]:
    """The `denyWrite` rules for these writable directories. `kept` are more paths that have to stay
    as they are. In `repos_in`, commands may create repositories."""
    out: list[str] = []
    for root in roots:
        check_root(root)
        out.append(str(root / PIN))
        out += [f"{root}/**/{any_case(name)}" for name in _ACTS_OUTSIDE]
        if root == repos_in:
            continue
        # Everything in a repository further down, and what acts in the one at the top.
        out.append(f"{root}/*/**/{any_case('.git')}")
        top = root / ".git"
        if top.is_dir():
            out += _acting(top)
        else:  # none yet, or a file that points at the real one
            out.append(f"{root}/{any_case('.git')}")
    if repo is not None:
        check_root(repo.common)
        out += _acting(repo.common)
        if repo.git_dir != repo.common:
            out = [rule for rule in out if rule != f"{repo.common}/{any_case('worktrees')}"]
            out += [f"{repo.git_dir}/{any_case(name)}" for name in _WORKTREE_ACTS]
            out.append(str(repo.git_dir / PIN))
    opened = [*roots, *([repo.git_dir, repo.common] if repo is not None else [])]
    for path in (*kept, *(repo.kept if repo is not None else ())):
        if any(root.is_relative_to(path) for root in roots):
            raise UnsafeEnvironment(
                "git's settings name a directory as hooks that must be writable"
            )
        if any(path.is_relative_to(d) for d in opened):
            check_root(path)
            out.append(str(path))
    return list(dict.fromkeys(out))


def _acting(git_dir: Path) -> list[str]:
    return [str(git_dir / PIN), *(f"{git_dir}/{any_case(name)}" for name in _GIT_ACTS)]
