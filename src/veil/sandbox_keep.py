"""What a command in the sandbox can't change, although it lies in a directory it can write.

Some files make other programs run something: git's config and hooks, Claude Code's settings, an
editor's tasks. Written in the sandbox, they would take effect outside, at your next `git status`.

git needs the most care. It runs commands from any config it finds (`core.fsmonitor`), and it finds
one through `.git`, `.git/commondir`, and each submodule listed in the index. So no new `.git` can
appear anywhere, and in an existing one only the data is writable. A directory can be renamed as a
whole, contents unseen, so this holds for the temporary directory too.

"Pinned" are directories that can be written to but not created, moved or removed themselves.
Otherwise one could be replaced by another, filled before.
"""

import fcntl
import os
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from veil.errors import UnsafeEnvironment
from veil.seatbelt import Kept, any_case, below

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


# Settings of the user that are useful inside and harmless: no programs, no addresses, no sign-ins.
_HARMLESS = (
    "user.name",
    "user.email",
    "init.defaultbranch",
    "core.autocrlf",
    "core.precomposeunicode",
    "core.quotepath",
    "pull.rebase",
    "pull.ff",
    "push.default",
    "merge.conflictstyle",
    "diff.algorithm",
    "rebase.autosquash",
    "rebase.autostash",
)


def harmless_settings(git: str | None, env: Mapping[str, str]) -> str:
    """The user's own git settings as a file for the sandbox, which can't read the real one."""
    lines = ["[core]\n\texcludesFile = /dev/null\n\tattributesFile = /dev/null\n"]
    for name in _HARMLESS if git is not None else ():
        try:
            done = subprocess.run(  # noqa: S603 - fixed arguments
                [git, "config", "--global", "--includes", "--get", name],
                cwd="/",
                env=dict(env),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, UnicodeDecodeError, subprocess.TimeoutExpired):
            continue
        value = done.stdout.removesuffix("\n")
        if done.returncode == 0 and value and value.isprintable():
            section, key = name.split(".")
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'[{section}]\n\t{key} = "{escaped}"\n')
    return "".join(lines)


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
            for directory, directories, files in os.walk(target):
                here = Path(directory)
                waiting += [here / n for n in (*directories, *files) if (here / n).is_symlink()]
    return found


def writable_git(repo: Repo | None, project: Path) -> list[Path]:
    """What of the repository has to be opened in addition to the project."""
    if repo is None:
        return []
    if repo.git_dir != repo.common:  # a linked worktree: its own data, and the shared history
        return [repo.git_dir, *(repo.common / name for name in _GIT_DATA)]
    return [] if repo.common.is_relative_to(project) else [repo.common]


def kept(
    roots: Sequence[Path],
    repo: Repo | None,
    *,
    also: Sequence[Path] = (),
    repos_in: Path | None = None,
) -> Kept:
    """What can't change in these writable directories. `also` are more such paths. In `repos_in`,
    commands may create repositories."""
    acts = "|".join(map(any_case, _ACTS_OUTSIDE))
    git = any_case(".git")
    paths: list[Path] = []
    patterns: list[str] = []
    pinned: list[Path] = list(roots)
    for root in roots:
        start = below(root)
        patterns.append(f"{start}(.*/)?({acts})(/|$)")
        if root == repos_in:
            continue
        # Everything in a repository further down, and what acts in the one at the top.
        patterns.append(f"{start}.+/{git}(/|$)")
        top = root / ".git"
        if top.is_dir():
            patterns.append(_acting(top, _GIT_ACTS))
            pinned.append(top)
        else:  # none yet, or a file that points at the real one
            patterns.append(f"{start}{git}(/|$)")
    opened = list(roots)
    if repo is not None:
        linked = repo.git_dir != repo.common
        shared = [name for name in _GIT_ACTS if not (linked and name == "worktrees")]
        patterns.append(_acting(repo.common, shared))
        if linked:
            patterns.append(_acting(repo.git_dir, _WORKTREE_ACTS))
        pinned += [repo.git_dir, repo.common]
        opened += [repo.git_dir, repo.common]
    for path in (*also, *(repo.kept if repo is not None else ())):
        if any(root.is_relative_to(path) for root in roots):
            raise UnsafeEnvironment(
                "git's settings name a directory as hooks that must be writable"
            )
        inside = [d for d in opened if path.is_relative_to(d)]
        if inside:
            paths.append(path)
            # Nor can a directory above it be moved away and replaced.
            pinned += [p for p in path.parents if any(p.is_relative_to(d) for d in inside)]
    # A whole directory could be moved to one of these places, already filled.
    entries = tuple(f"{below(root)}(.*/)?{any_case('.claude')}$" for root in roots)
    return Kept(_once(paths), _once(patterns), _once(pinned), entries)


def _once(items: Iterable) -> tuple:
    return tuple(dict.fromkeys(items))


def _acting(git_dir: Path, names: Sequence[str]) -> str:
    return f"{below(git_dir)}({'|'.join(map(any_case, names))})(/|$)"
