"""agentguard/snapshot.py, risk.py and rules.py: keep work, ask first, show new rules."""

import json
import subprocess
from pathlib import Path

import pytest

from veil.agentguard import snapshot
from veil.agentguard.hook import evaluate_pre_with_risks
from veil.agentguard.review import parse_unified_diff, scan_diffs
from veil.cli import main


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c",  # noqa: S607
          "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=repo, capture_output=True, text=True, check=True,
    )  # fmt: skip
    return done.stdout


@pytest.fixture
def repo(tmp_path, monkeypatch) -> Path:
    """A repository with committed, changed, untracked and ignored files; private state dirs."""
    for name in ("HOME", "XDG_STATE_HOME", "CLAUDE_CONFIG_DIR"):
        (tmp_path / name).mkdir()
        monkeypatch.setenv(name, str(tmp_path / name))
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "data").mkdir()
    (repo / "build").mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / ".gitignore").write_text("data/\nbuild/\n")
    (repo / "src" / "app.py").write_text("one\n")
    (repo / "src" / "same.py").write_text("same\n")
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "first")
    (repo / "src" / "app.py").write_text("two, not committed\n")
    (repo / "new file.txt").write_text("untracked\n")
    (repo / "data" / "set.csv").write_text("ignored\n")
    (repo / "build" / "out.o").write_text("made\n")
    monkeypatch.chdir(repo)
    return repo


def hook(monkeypatch, capsys, event: str, repo: Path, **fields) -> dict:
    payload = {"session_id": "s1", "cwd": str(repo), **fields}
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(payload)))
    capsys.readouterr()
    assert main(["agent-guard", "hook", event]) == 0
    out = capsys.readouterr().out
    return json.loads(out) if out.strip() else {}


def bash(monkeypatch, capsys, repo: Path, command: str) -> dict:
    out = hook(monkeypatch, capsys, "pre", repo, tool_name="Bash", tool_input={"command": command})
    return out.get("hookSpecificOutput", {})


# ── snapshots ────────────────────────────────────────────────────────────────


def test_a_snapshot_brings_lost_work_back_and_touches_nothing_else(repo, capsys):
    before = (git(repo, "status", "--porcelain"), git(repo, "rev-parse", "HEAD"))
    index = (repo / ".git" / "index").read_bytes()
    taken = snapshot.take(repo, "test")
    assert (git(repo, "status", "--porcelain"), git(repo, "rev-parse", "HEAD")) == before
    assert (repo / ".git" / "index").read_bytes() == index
    assert git(repo, "branch", "--list").split() == ["*", "main"]

    git(repo, "reset", "-q", "--hard")
    (repo / "new file.txt").unlink()
    (repo / "later.txt").write_text("made afterwards\n")
    assert main(["agent-guard", "snapshots", "restore", taken.id]) == 0
    assert (repo / "src" / "app.py").read_text() == "two, not committed\n"
    assert (repo / "new file.txt").read_text() == "untracked\n"
    assert (repo / "later.txt").exists()  # made since then: stays
    out = capsys.readouterr().out
    assert "restored 2 files" in out

    undo = out.split()[-1]  # the state before the restore is a snapshot too
    assert main(["agent-guard", "snapshots", "restore", undo]) == 0
    assert (repo / "src" / "app.py").read_text() == "one\n"


def test_restore_only_the_given_path_from_a_subfolder(repo, monkeypatch):
    taken = snapshot.take(repo, "test")
    (repo / "src" / "app.py").write_text("broken\n")
    (repo / "new file.txt").write_text("keep this one\n")
    monkeypatch.chdir(repo / "src")
    assert main(["agent-guard", "snapshots", "restore", taken.id, "app.py"]) == 0
    assert (repo / "src" / "app.py").read_text() == "two, not committed\n"
    assert (repo / "new file.txt").read_text() == "keep this one\n"


def test_what_is_in_a_snapshot(repo, monkeypatch):
    monkeypatch.setattr(snapshot, "MAX_FILE_BYTES", 20)
    (repo / "large.bin").write_text("x" * 21)
    (repo / "persona.yaml").write_text("secret\n")
    (repo / "inner").mkdir()
    git(repo / "inner", "init", "-q")
    (repo / "inner" / "f").write_text("f")
    (repo / "-odd *name").write_text("odd\n")
    taken = snapshot.take(repo, "test")
    names = git(repo, "ls-tree", "-r", "-z", "--name-only", taken.commit).split("\0")
    assert {"-odd *name", "new file.txt", "src/app.py", "src/same.py"} <= set(names)
    assert not {"large.bin", "persona.yaml", "data/set.csv", "inner", "inner/f"} & set(names)
    assert taken.skipped == 3


def test_an_unchanged_tree_makes_no_new_snapshot_and_old_ones_go(repo, monkeypatch, capsys):
    monkeypatch.setattr(snapshot, "KEEP", 3)
    first = snapshot.take(repo, "test")
    assert snapshot.take(repo, "again") == first
    for i in range(4):
        (repo / "src" / "app.py").write_text(f"{i}\n")
        last = snapshot.take(repo, f"n{i}")
    assert main(["agent-guard", "snapshots"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[-1] for line in lines] == ["n3", "n2", "n1"]
    assert lines[0].startswith(last.id)


def test_a_repository_without_a_commit_and_a_second_worktree(repo, tmp_path):
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    git(fresh, "init", "-q")
    (fresh / "a").write_text("a")
    assert git(fresh, "show", f"{snapshot.take(fresh, 'x').commit}:a") == "a"

    other = tmp_path / "other"
    git(repo, "worktree", "add", "-q", str(other))
    mine = snapshot.take(repo, "mine")
    snapshot.take(other, "theirs")
    assert [s.reason for s in snapshot._list(repo)] == ["mine"]
    git(repo, "worktree", "remove", "--force", str(other))
    assert git(repo, "for-each-ref", snapshot.ROOT).count("\n") == 2  # it outlives the worktree
    assert str(repo) not in git(repo, "for-each-ref", "--format=%(refname) %(contents)")
    assert mine.reason == "mine"


def test_a_merge_conflict_can_be_snapshotted(repo):
    git(repo, "commit", "-qam", "two")
    git(repo, "checkout", "-q", "-b", "b", "HEAD~1")
    (repo / "src" / "app.py").write_text("three\n")
    git(repo, "commit", "-qam", "three")
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, "merge", "main")
    taken = snapshot.take(repo, "conflict")
    assert "<<<<<<<" in git(repo, "show", f"{taken.commit}:src/app.py")
    assert git(repo, "status", "--porcelain").startswith("UU")


@pytest.mark.parametrize("wanted", ["abc", "ffffffff", "--patch", "HEAD"])
def test_an_unknown_id_is_an_error(repo, wanted):
    snapshot.take(repo, "test")
    with pytest.raises(snapshot.SnapshotError):
        snapshot.run_restore(repo, wanted, [])


def test_diff_shows_what_changed_since(repo, capsys):
    taken = snapshot.take(repo, "test")
    (repo / "src" / "app.py").write_text("four\n")
    (repo / "extra").write_text("x\n")
    assert main(["agent-guard", "snapshots", "diff", taken.id]) == 0
    out = capsys.readouterr().out
    assert "src/app.py" in out
    assert "extra" in out
    assert "new file.txt" not in out


# ── the prompt hook ──────────────────────────────────────────────────────────


def test_the_prompt_hook_takes_a_snapshot_silently_and_keeps_the_review_base(
    repo, monkeypatch, capsys
):
    from veil.agentguard.hook import _read_session_state

    assert hook(monkeypatch, capsys, "prompt", repo, prompt="do it") == {}
    assert [s.reason for s in snapshot._list(repo)] == ["before a prompt"]
    assert _read_session_state("s1")["head"] == git(repo, "rev-parse", "HEAD").strip()


def test_the_prompt_hook_says_once_that_there_is_no_repository(tmp_path, repo, monkeypatch, capsys):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert "not a git repository" in hook(monkeypatch, capsys, "prompt", plain)["systemMessage"]
    assert hook(monkeypatch, capsys, "prompt", plain) == {}


def test_a_failed_snapshot_is_shown_and_the_prompt_goes_through(repo, monkeypatch, capsys):
    def fail(*_args):
        raise snapshot.SnapshotError("git took too long")

    monkeypatch.setattr(snapshot, "take", fail)
    out = hook(monkeypatch, capsys, "prompt", repo)
    assert out == {"systemMessage": "veil agent-guard: no snapshot this time (git took too long)"}


def test_snapshots_and_questions_can_be_turned_off(repo, monkeypatch, capsys):
    (repo / ".veil-agent-guard.toml").write_text("snapshots = false\nask_risky = false\n")
    hook(monkeypatch, capsys, "prompt", repo)
    assert bash(monkeypatch, capsys, repo, "git restore src/app.py") == {}
    assert snapshot._list(repo) == []


# ── asking first ─────────────────────────────────────────────────────────────

ASKED = {
    "git restore src/app.py": "git-discard-changes",
    "git restore --source HEAD -- src": "git-discard-changes",
    "git restore -SW src/app.py": "git-discard-changes",
    "git checkout -- src/app.py": "git-discard-changes",
    "git checkout src/app.py": "git-discard-changes",
    "git checkout HEAD src/app.py": "git-discard-changes",
    "git checkout -f": "git-discard-changes",
    "git switch --discard-changes main": "git-discard-changes",
    "git -C src restore app.py": "git-discard-changes",
    "git stash drop": "git-stash-drop",
    "git stash clear": "git-stash-drop",
    "git branch -D old": "git-branch-delete",
    "git worktree remove --force x": "git-worktree-remove",
    "git reflog expire --expire=now --all": "git-history-prune",
    "git gc --prune=now": "git-history-prune",
    "git push origin --delete old": "git-push-delete",
    "git push origin :old": "git-push-delete",
    "rm -rf src": "rm-uncommitted",
    "rm -r 'new file.txt' src": "rm-uncommitted",
    "rm -rf data": "rm-no-copy",
    "rm data/set.csv": "rm-no-copy",
    "bash -c 'git stash clear'": "git-stash-drop",
    "ls && git stash clear": "git-stash-drop",
}
ALLOWED = [
    "git restore src/same.py", "git restore --staged src/app.py", "git checkout main",
    "git checkout -b topic", "git switch -c topic", "git stash", "git stash pop",
    "git branch -d old", "git push origin main", "git worktree remove x", "git gc",
    "rm -rf build", "rm -rf src/__pycache__ node_modules", "rm src/same.py", "rm -f missing",
]  # fmt: skip


@pytest.mark.parametrize(("command", "rule"), ASKED.items())
def test_commands_that_can_lose_work_are_asked_about(repo, monkeypatch, capsys, command, rule):
    out = bash(monkeypatch, capsys, repo, command)
    assert out["permissionDecision"] == "ask"
    assert rule in out["permissionDecisionReason"]
    assert snapshot._list(repo)[0].id in out["permissionDecisionReason"]
    covered = "restore" in out["permissionDecisionReason"].partition("Snapshot")[2]
    assert covered is (rule in ("git-discard-changes", "rm-uncommitted"))


@pytest.mark.parametrize("command", ALLOWED)
def test_commands_that_lose_nothing_are_not(repo, monkeypatch, capsys, command):
    assert bash(monkeypatch, capsys, repo, command) == {}


def test_deleting_one_untracked_file_only_takes_a_snapshot(repo, monkeypatch, capsys):
    assert bash(monkeypatch, capsys, repo, "rm 'new file.txt'") == {}
    assert [s.reason for s in snapshot._list(repo)] == ["before a risky command"]


@pytest.mark.parametrize(
    "command",
    [
        "git stash clear; git reset --hard",
        "git restore src/app.py && git push --force",
        f"git update-ref -d {snapshot.ROOT}/x/y",
        f"git push origin --delete {snapshot.ROOT}/x/y",
        "rm -rf .git",
    ],
)
def test_a_block_wins_over_a_question(repo, command):
    payload = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(repo)}
    decision, _ = evaluate_pre_with_risks(payload)
    assert not decision.allowed


# ── rules Claude writes for itself ───────────────────────────────────────────


def test_new_rules_are_shown_once_at_the_end_of_the_turn(repo, tmp_path, monkeypatch, capsys):
    project = tmp_path / "projects" / "p"
    (project / "memory").mkdir(parents=True)
    (repo / "CLAUDE.md").write_text("Old rule\nGone rule\n")
    fields = {"transcript_path": str(project / "s1.jsonl")}
    hook(monkeypatch, capsys, "prompt", repo, **fields)
    (repo / "CLAUDE.md").write_text("Old rule\nNever train more than 400 steps\x1b[2J\n")
    (project / "memory" / "speed.md").write_text("expect 550 steps a second\n")
    message = hook(monkeypatch, capsys, "stop", repo, **fields)["systemMessage"]
    assert "CLAUDE.md: + Never train more than 400 steps[2J" in message
    assert "memory/speed.md: + expect 550 steps a second" in message
    assert "CLAUDE.md: 1 line removed" in message
    assert "Old rule" not in message
    assert str(tmp_path) not in message
    assert hook(monkeypatch, capsys, "stop", repo, **fields) == {}


def test_an_interrupted_turn_is_reported_at_the_next_stop(repo, monkeypatch, capsys):
    hook(monkeypatch, capsys, "prompt", repo)
    (repo / "AGENTS.md").write_text("New rule\n")
    hook(monkeypatch, capsys, "prompt", repo)  # no Stop in between
    assert "New rule" in hook(monkeypatch, capsys, "stop", repo)["systemMessage"]


def test_the_state_file_holds_no_rule_text(repo, monkeypatch, capsys):
    (repo / "CLAUDE.md").write_text("Zebra rule\n")
    hook(monkeypatch, capsys, "prompt", repo)
    from veil.agentguard.config import session_state_path

    assert "Zebra" not in session_state_path("s1").read_text()


# ── training code ────────────────────────────────────────────────────────────


def findings(path: str, old: str, new: str) -> set[str]:
    diff = f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,1 @@\n-{old}\n+{new}\n"
    return {f.rule_id for f in scan_diffs(parse_unified_diff(diff))}


@pytest.mark.parametrize(
    ("path", "old", "new", "rule"),
    [
        ("train.py", "p.requires_grad = True", "p.requires_grad = False", "ml-layers-frozen"),
        ("train.py", "x = 1", "text_encoder.requires_grad_(False)", "ml-layers-frozen"),
        ("train.py", "ds = load('real.csv')", "ds = make_synthetic_data()", "ml-data-replaced"),
        ("train.py", "x = torch.load(p)", "x = torch.randn(4, 8)", "ml-data-replaced"),
        ("config.yaml", "steps: 24000", "steps: 400", "ml-budget-changed"),
        (
            "conf.json",
            '"max_train_samples": 90000,',
            '"max_train_samples": 9,',
            "ml-budget-changed",
        ),
        ("train.py", "max_steps = 24000", "max_steps = 400", "ml-budget-changed"),
    ],
)
def test_training_changes_are_flagged(path, old, new, rule):
    assert rule in findings(path, old, new)


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (".github/workflows/x.yml", "    steps:", "    steps: # all"),
        ("app.py", "num_samples = 3", "num_samples = 4"),
        ("app.py", "a = 1", "fake_data = 2"),
        ("train.py", "a = 1", "noise = torch.randn(4)"),
        ("notes.md", "steps: 24000", "steps: 400"),
        ("tests/test_train.py", "a = 1", "fake_batch = make()"),
    ],
)
def test_ordinary_changes_are_not(path, old, new):
    new_rules = {"ml-layers-frozen", "ml-data-replaced", "ml-budget-changed"}
    assert not findings(path, old, new) & new_rules
