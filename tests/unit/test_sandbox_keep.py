"""What stays as it is in a writable directory. `test_seatbelt.py` tries such rules for real."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from veil import sandbox_keep, seatbelt
from veil.errors import UnsafeEnvironment

GIT = shutil.which("git")
pytestmark = pytest.mark.skipif(GIT is None, reason="needs git")


def _git(where: Path, *arguments: str) -> None:
    identity = ("-c", "user.name=Jane Doe", "-c", "user.email=jane@example.test")
    subprocess.run([GIT, *identity, *arguments], cwd=where, check=True, capture_output=True)


@pytest.fixture(autouse=True)
def no_settings_of_the_developer(monkeypatch):
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def project(tmp_path) -> Path:
    project = (tmp_path / "app").resolve()
    project.mkdir()
    _git(project, "init", "-q")
    _git(project, "commit", "-q", "--allow-empty", "-m", "first")
    return project


def _find(project: Path) -> sandbox_keep.Repo | None:
    return sandbox_keep.find_repo(project, GIT, os.environ)


def _kept(rules: seatbelt.Kept, path: Path) -> bool:
    return any(path.is_relative_to(p) for p in rules.paths) or any(
        re.search(p, str(path)) for p in rules.patterns
    )


@pytest.mark.parametrize(
    "name",
    [
        ".git/config",
        ".git/CONFIG",
        ".git/config.worktree",
        ".git/hooks/pre-commit",
        ".git/commondir",
        ".git/modules/lib/config",
        ".git/worktrees/other/gitdir",
        "lib/.git",
        "lib/deep/.GIT/config",
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".claude/skills/x/SKILL.md",
        "sub/.claude/hooks/x.sh",
        ".husky/pre-commit",
        ".vscode/tasks.json",
        ".mcp.json",
    ],
)
def test_what_acts_outside_stays_as_it_is(project, name):
    assert _kept(sandbox_keep.kept([project], _find(project)), project / name)


@pytest.mark.parametrize(
    "name",
    ["a.py", ".git/index", ".git/HEAD", ".git/objects/ab/cd", ".git/refs/heads/x", ".gitignore"],
)
def test_files_and_commits_can_be_written(project, name):
    assert not _kept(sandbox_keep.kept([project], _find(project)), project / name)


def test_the_directories_themselves_cannot_be_moved(project):
    rules = sandbox_keep.kept([project], _find(project))
    assert {project, project / ".git"} <= set(rules.pinned)
    assert any(re.search(p, str(project / "a" / ".Claude")) for p in rules.pinned_patterns)


def test_a_directory_above_a_kept_file_cannot_be_moved(project):
    rules = sandbox_keep.kept([project], None, also=[project / "a" / "b" / "hooks"])
    assert {project / "a", project / "a" / "b"} <= set(rules.pinned)
    assert project.parent not in rules.pinned


def test_without_a_repository_none_can_appear(tmp_path):
    root = tmp_path.resolve()
    assert _find(root) is None
    rules = sandbox_keep.kept([root], None)
    assert _kept(rules, root / ".git" / "config")
    assert _kept(rules, root / "x" / ".git")


def test_repositories_are_allowed_only_where_it_was_asked(tmp_path):
    project, temp = tmp_path / "project", tmp_path / "temp"
    rules = sandbox_keep.kept([project, temp], None, repos_in=temp)
    assert _kept(rules, project / "x" / ".git")
    assert not _kept(rules, temp / "x" / ".git")
    assert _kept(rules, temp / "x" / ".claude" / "settings.json")


def test_a_linked_worktree_can_commit_but_not_change_what_acts(project, tmp_path):
    linked = tmp_path.resolve() / "linked"
    _git(project, "worktree", "add", "-q", str(linked))
    repo = _find(linked)
    git = project / ".git"
    assert (repo.git_dir, repo.common) == (git / "worktrees" / "linked", git)
    opened = sandbox_keep.writable_git(repo, linked)
    assert repo.git_dir in opened
    assert repo.common / "objects" in opened
    assert repo.common not in opened
    rules = sandbox_keep.kept([linked], repo)
    for path in (
        linked / ".git",
        repo.common / "config",
        repo.common / "hooks" / "pre-commit",
        repo.git_dir / "commondir",
        repo.git_dir / "config.worktree",
    ):
        assert _kept(rules, path), path
    for path in (repo.git_dir / "index", repo.git_dir / "HEAD", repo.common / "objects" / "ab"):
        assert not _kept(rules, path), path


def test_a_hooks_directory_elsewhere_in_the_project_is_kept(project):
    _git(project, "config", "core.hooksPath", "tools/hooks")
    (project / "src").mkdir()
    repo = _find(project / "src")
    assert _kept(sandbox_keep.kept([project], repo), project / "tools" / "hooks" / "pre-commit")


def test_every_settings_file_git_reads_is_kept(project, tmp_path, monkeypatch):
    """Also one that doesn't exist yet, one for another case, and one named by such a file."""
    everyone = tmp_path / "gitconfig"
    everyone.symlink_to(project / "dotfile")
    (project / "dotfile").write_text("[include]\n\tpath = app/from-dotfile\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(everyone))
    _git(project, "config", "include.path", "../shared.gitconfig")
    _git(project, "config", "includeIf.onbranch:never.path", "../later.gitconfig")
    (project / "later.gitconfig").write_text("[include]\n\tpath = deep/last\n")
    rules = sandbox_keep.kept([project], _find(project))
    for name in ("shared.gitconfig", "later.gitconfig", "deep/last", "dotfile", "from-dotfile"):
        assert _kept(rules, project / name), name
    assert not _kept(rules, project / "deep" / "other")


def test_settings_files_that_include_each_other_come_to_an_end(project):
    _git(project, "config", "include.path", "../a")
    (project / "a").write_text("[include]\n\tpath = a\n\tpath = .git/config\n")
    with pytest.raises(UnsafeEnvironment):  # git itself refuses a circle
        _find(project)


def test_hooks_in_the_project_directory_itself_are_refused(project):
    _git(project, "config", "core.hooksPath", ".")
    with pytest.raises(UnsafeEnvironment):
        sandbox_keep.kept([project], _find(project))


def test_what_a_protected_place_links_to_is_kept(tmp_path):
    root = tmp_path.resolve()
    for name in (".agents/skills/a", ".claude/skills/own", "tools", "all"):
        (root / name).mkdir(parents=True)
    (root / ".claude" / "skills" / "a").symlink_to("../../.agents/skills/a")
    (root / ".agents" / "skills" / "a" / "run.sh").symlink_to("../../../tools/run.sh")
    (root / ".claude" / "skills" / "self").symlink_to("../..")
    (root / ".claude" / "hooks").symlink_to("../all")
    links = sandbox_keep.links_in(root)
    assert set(links) == {root / ".agents/skills/a", root / "tools/run.sh", root / "all"}
    rules = sandbox_keep.kept([root], None, also=links)
    assert _kept(rules, root / ".agents" / "skills" / "a" / "SKILL.md")
    assert not _kept(rules, root / "src" / "a.py")


@pytest.mark.skipif(sys.platform != "darwin", reason="the disk ignores letter case on a Mac")
def test_a_path_is_spelled_as_on_the_disk(tmp_path):
    root = tmp_path.resolve()
    (root / "Work").mkdir()
    if not (root / "WORK").exists():
        pytest.skip("this disk minds letter case")
    assert sandbox_keep.real_path(root / "WORK") == root / "Work"
    assert sandbox_keep.real_path(root / "wORK" / "new" / "File") == root / "Work" / "new" / "File"


def test_from_a_subdirectory_the_repository_is_opened(project):
    (project / "src").mkdir()
    repo = _find(project / "src")
    assert sandbox_keep.writable_git(repo, project / "src") == [project / ".git"]
    assert sandbox_keep.writable_git(repo, project) == []


def test_a_repository_git_cannot_read_stops_the_start(tmp_path):
    (tmp_path / ".git").write_text("gitdir: /nowhere\n")
    with pytest.raises(UnsafeEnvironment):
        _find(tmp_path)


def test_a_git_that_does_not_answer_stops_the_start(tmp_path):
    with pytest.raises(UnsafeEnvironment):
        sandbox_keep.find_repo(tmp_path, str(tmp_path / "missing"), {})
    assert sandbox_keep.find_repo(tmp_path, None, {}) is None


def test_only_harmless_settings_of_the_user_go_in(tmp_path, monkeypatch):
    own = tmp_path / "gitconfig"
    own.write_text(
        '[user]\n\tname = Jane \\"J\\" Doe\n\temail = jane@example.test\n'
        "[credential]\n\thelper = !steal\n[core]\n\tfsmonitor = run-me\n\tsshCommand = run-me\n"
        "[http]\n\textraHeader = secret\n[alias]\n\tx = !run-me\n[pull]\n\trebase = true\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(own))
    made = tmp_path / "made"
    made.write_text(sandbox_keep.harmless_settings(GIT, os.environ))
    listed = subprocess.run(
        [GIT, "config", "--file", str(made), "--list"], capture_output=True, text=True, check=True
    ).stdout.splitlines()
    assert listed == [
        "core.excludesfile=/dev/null",
        "core.attributesfile=/dev/null",
        'user.name=Jane "J" Doe',
        "user.email=jane@example.test",
        "pull.rebase=true",
    ]
