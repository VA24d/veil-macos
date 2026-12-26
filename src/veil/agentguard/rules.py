"""Show the user when the rules Claude follows changed: `CLAUDE.md`, `AGENTS.md`, its memory.

Claude reads these files at every start, and it can write them. A rule it made up during one task
("never train more than 400 steps") then steers every later session, and nobody asked for it.
The Stop hook lists new lines for the user. It never blocks: writing a note is often what the
user wanted.

Between two checks only a hash of each line is stored, never the text.
"""

import hashlib
import os
import unicodedata
from pathlib import Path
from typing import Any

_MAX_BYTES = 256 * 1024
_MAX_FILES = 300
_MAX_SHOWN = 8
_MAX_WIDTH = 160
_PROJECT = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude/CLAUDE.md")


def _files(payload: dict[str, Any], cwd: Path) -> dict[str, Path]:
    """Label → file. Labels are what the user sees: no home or project path."""
    found = {name: cwd / name for name in _PROJECT}
    found |= {
        f".claude/rules/{p.relative_to(cwd / '.claude/rules')}": p
        for p in _markdown(cwd / ".claude" / "rules")
    }
    value = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    home = Path(value) if value else Path.home() / ".claude"
    found["~/.claude/CLAUDE.md"] = home / "CLAUDE.md"
    found |= {f"~/.claude/rules/{p.name}": p for p in _markdown(home / "rules")}
    transcript = payload.get("transcript_path")
    if isinstance(transcript, str) and transcript:
        memory = Path(transcript).expanduser().parent / "memory"
        found |= {f"memory/{p.relative_to(memory)}": p for p in _markdown(memory)}
    return dict(list(found.items())[:_MAX_FILES])


def _markdown(folder: Path) -> list[Path]:
    try:
        return sorted(folder.rglob("*.md")) if folder.is_dir() else []
    except OSError:
        return []


def _lines(path: Path) -> list[str]:
    try:
        if not path.is_file() or path.stat().st_size > _MAX_BYTES:
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


def _mark(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8", "replace")).hexdigest()[:16]


def baseline(payload: dict[str, Any], cwd: Path) -> dict[str, list[str]]:
    """What the files hold now, as one hash per line."""
    marks = {
        label: [_mark(line) for line in _lines(p)] for label, p in _files(payload, cwd).items()
    }
    return {label: found for label, found in marks.items() if found}


def note(before: object, payload: dict[str, Any], cwd: Path) -> str | None:
    """The message for the user, or None when no line was added or removed since `before`."""
    if not isinstance(before, dict):
        return None
    added: list[str] = []
    removed: list[str] = []
    files = _files(payload, cwd)
    for label, path in files.items():
        old = before.get(label)
        known = set(old) if isinstance(old, list) else set()
        lines = _lines(path)
        added += [f"  {label}: + {_shown(line)}" for line in lines if _mark(line) not in known]
        gone = len(known - {_mark(line) for line in lines})
        removed += [f"  {label}: {gone} line{'s' * (gone != 1)} removed"] if gone else []
    for label in before.keys() - files.keys():
        removed.append(f"  {label}: deleted")
    if not added and not removed:
        return None
    out = ["veil agent-guard: rules Claude follows changed since the last check. Still want them?"]
    out += added[:_MAX_SHOWN]
    if len(added) > _MAX_SHOWN:
        out.append(f"  and {len(added) - _MAX_SHOWN} more new lines")
    return "\n".join([*out, *removed[:_MAX_SHOWN]])


def _shown(line: str) -> str:
    """One line, safe for a terminal."""
    clean = "".join(ch for ch in line if unicodedata.category(ch)[0] != "C")
    return clean if len(clean) <= _MAX_WIDTH else clean[: _MAX_WIDTH - 3] + "..."
