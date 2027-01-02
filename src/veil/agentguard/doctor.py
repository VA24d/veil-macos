"""`veil agent-guard doctor`: check the guard and what Claude Code sends or keeps.

Reads the user, project and local Claude Code settings and the process environment. It
changes nothing. Each line is `ok`, `warn` or `info`; any `warn` gives exit code 1.
"""

import json
import os
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from veil import ui
from veil.agentguard.config import load_config
from veil.exitcodes import ExitCode

_MAX_SETTINGS_BYTES = 1_048_576
_HOOK_MARK = " -m veil agent-guard hook "
_VEIL_HOOK_PREFIX = "veil agent-guard hook "
_HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")
_NOTICE_FILES = ("CLAUDE.md", "AGENTS.md")
_NOTICE_BEGIN = "<!-- veil:begin -->"
_DEFAULT_CLEANUP_DAYS = 30

# Each turns off one thing Claude Code sends to Anthropic (code.claude.com/docs/en/data-usage).
OPT_OUTS = {
    "DISABLE_TELEMETRY": "usage metrics",
    "DISABLE_ERROR_REPORTING": "error reports",
    "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "session survey (its 'share transcript' step)",
    "DISABLE_FEEDBACK_COMMAND": "/feedback, /bug and /share transcript uploads",
}
ALL_TRAFFIC_OFF = "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"
_OTEL_CONTENT = ("OTEL_LOG_USER_PROMPTS", "OTEL_LOG_TOOL_DETAILS", "OTEL_LOG_TOOL_CONTENT")


@dataclass(frozen=True)
class Check:
    level: str  # "ok", "warn" or "info"
    message: str


def user_config_dir() -> Path:
    value = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(value).expanduser() if value else Path.home() / ".claude"


def read_settings(path: Path) -> dict[str, Any]:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_SETTINGS_BYTES:
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _truthy(value: object) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def effective_env(layers: list[dict[str, Any]], environ: dict[str, str]) -> dict[str, str]:
    """Settings `env` blocks in load order (user, project, local), then the process env."""
    merged: dict[str, str] = {}
    for layer in layers:
        env = layer.get("env")
        if isinstance(env, dict):
            merged.update({str(k): str(v) for k, v in env.items()})
    merged.update(environ)
    return merged


def _veil_hook_commands(entries: object) -> list[str]:
    if not isinstance(entries, list):
        return []
    commands: list[str] = []
    for entry in entries:
        hooks = entry.get("hooks") if isinstance(entry, dict) else None
        if not isinstance(hooks, list):
            continue
        for h in hooks:
            if not isinstance(h, dict):
                continue
            cmd = str(h.get("command", ""))
            if _HOOK_MARK in cmd or cmd.startswith(_VEIL_HOOK_PREFIX):
                commands.append(cmd)
    return commands


def _hook_executable_ok(command: str) -> bool:
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens:
        return False
    exe = tokens[0]
    if "/" not in exe and "\\" not in exe:
        return shutil.which(exe) is not None
    return Path(exe).is_file()


def _table(settings: dict[str, Any], key: str) -> dict[str, Any]:
    value = settings.get(key)
    return value if isinstance(value, dict) else {}


def guard_checks(project: dict[str, Any]) -> list[Check]:
    hooks = _table(project, "hooks")
    by_event = {e: _veil_hook_commands(hooks.get(e)) for e in _HOOK_EVENTS}
    missing = [e for e, cmds in by_event.items() if not cmds]
    broken = [
        e for e, cmds in by_event.items() if cmds and not any(_hook_executable_ok(c) for c in cmds)
    ]
    checks = [
        Check("ok", "agent-guard hooks installed")
        if not missing
        else Check("warn", f"agent-guard hooks missing for {', '.join(missing)}: run install")
    ]
    if broken:
        checks.append(
            Check(
                "warn",
                f"agent-guard hook interpreter missing for {', '.join(broken)}: run install",
            )
        )
    sandbox = _table(project, "sandbox")
    if sandbox.get("enabled") is True and sandbox.get("allowUnsandboxedCommands") is False:
        checks.append(Check("ok", "shell commands run in the OS sandbox with no escape"))
    else:
        checks.append(Check("warn", "the OS sandbox is off or allows unsandboxed commands"))
    if sandbox.get("enabled") is True and sandbox.get("failIfUnavailable") is not True:
        checks.append(
            Check("warn", "if the OS sandbox can't start, commands run without it: run install")
        )
    if _table(project, "permissions").get("disableBypassPermissionsMode") == "disable":
        checks.append(Check("ok", "bypass-permissions mode is disabled"))
    else:
        checks.append(Check("warn", "the agent can be switched to bypass-permissions mode"))
    return checks


def notice_checks(project_dir: Path, project: dict[str, Any]) -> list[Check]:
    hooks = _table(project, "hooks")
    if not any(_veil_hook_commands(hooks.get(e)) for e in _HOOK_EVENTS):
        return []
    missing_docs: list[str] = []
    for name in _NOTICE_FILES:
        doc = project_dir / name
        try:
            text = doc.read_text(encoding="utf-8") if doc.is_file() and not doc.is_symlink() else ""
        except (OSError, UnicodeDecodeError):
            text = ""
        if _NOTICE_BEGIN not in text:
            missing_docs.append(name)
    if missing_docs:
        # Optional: the SessionStart hook gives the agent the same text.
        return [
            Check(
                "info",
                f"veil notice block not in {', '.join(missing_docs)} "
                "(optional; `install --notice` writes it)",
            )
        ]
    return [Check("ok", f"veil notice blocks present ({', '.join(_NOTICE_FILES)})")]


def telemetry_checks(env: dict[str, str]) -> list[Check]:
    """What Claude Code sends to Anthropic and its vendors with this effective env."""
    checks: list[Check] = []
    all_off = env.get(ALL_TRAFFIC_OFF, "").strip()
    if all_off:  # Claude Code counts any non-empty value, "0" and "false" included
        checks.append(Check("ok", f"{ALL_TRAFFIC_OFF} turns off all non-essential traffic"))
        checks.append(
            Check(
                "info",
                "Claude Code does not update itself or its plugins, and Remote Control is "
                f"unavailable ({ALL_TRAFFIC_OFF}); run `claude update` by hand",
            )
        )
        if not _truthy(all_off):
            checks.append(
                Check("info", f"{ALL_TRAFFIC_OFF}={all_off!r} still counts as on (any value does)")
            )
    else:
        for name, what in OPT_OUTS.items():
            if _truthy(env.get(name)):
                checks.append(Check("ok", f"{what}: off ({name})"))
            else:
                checks.append(Check("warn", f"{what}: on; set {name}=1"))
    if _truthy(env.get("CLAUDE_CODE_ENABLE_TELEMETRY")):
        exported = [name for name in _OTEL_CONTENT if _truthy(env.get(name))]
        if exported:
            checks.append(
                Check(
                    "warn",
                    f"OpenTelemetry export includes prompt or tool content ({', '.join(exported)})",
                )
            )
        else:
            checks.append(Check("info", "OpenTelemetry export is on, without prompt content"))
    return checks


def privacy_checks(env: dict[str, str], cleanup_days: object) -> list[Check]:
    checks = telemetry_checks(env)
    days = cleanup_days if isinstance(cleanup_days, int) else _DEFAULT_CLEANUP_DAYS
    if days > _DEFAULT_CLEANUP_DAYS:
        checks.append(
            Check(
                "warn",
                f"plaintext transcripts in ~/.claude/projects are kept {days} days "
                f"(cleanupPeriodDays); {_DEFAULT_CLEANUP_DAYS} is the default",
            )
        )
    else:
        checks.append(Check("ok", f"local transcripts are kept {days} days"))
    checks.append(
        Check(
            "info",
            "on Free, Pro, Max and Ultra, whether chats train models is set only at "
            "claude.ai/settings/data-privacy-controls",
        )
    )
    return checks


def _is_editable_install() -> bool:
    from importlib import metadata

    try:
        raw = metadata.distribution("project-veil").read_text("direct_url.json")
        info = json.loads(raw) if raw else {}
    except (metadata.PackageNotFoundError, json.JSONDecodeError, OSError, ValueError):
        return False
    dir_info = info.get("dir_info") if isinstance(info, dict) else None
    return isinstance(dir_info, dict) and dir_info.get("editable") is True


# Run by the recorded interpreter in isolated mode: where it imports veil from, and whether that
# install is editable. Prints two lines: the package file, then True or False.
_PROBE_CODE = (
    "import json, veil\n"
    "from importlib import metadata\n"
    "e = False\n"
    "try:\n"
    "    raw = metadata.distribution('project-veil').read_text('direct_url.json')\n"
    "    d = (json.loads(raw) if raw else {}).get('dir_info')\n"
    "    e = isinstance(d, dict) and d.get('editable') is True\n"
    "except Exception:\n"
    "    pass\n"
    "print(veil.__file__)\n"
    "print(e)\n"
)
_PROBE_TIMEOUT = 10


def veil_import_problems(package_file: str, editable: bool, project_dir: Path) -> list[str]:
    """Why a veil imported from `package_file` is unsafe to run in the hooks: they run outside
    the sandbox, so it must not be code the agent can edit (a checkout inside the project, an
    editable install)."""
    problems: list[str] = []
    try:
        if Path(package_file).resolve().is_relative_to(project_dir.resolve()):
            problems.append("is imported from inside this project directory")
    except (OSError, ValueError):
        pass
    if editable:
        problems.append("is an editable install")
    return problems


def current_veil_problems(project_dir: Path) -> list[str]:
    """`veil_import_problems` for the veil running now (what `install` would record)."""
    import veil

    return veil_import_problems(veil.__file__ or "", _is_editable_install(), project_dir)


def recorded_interpreter(project: dict[str, Any]) -> str | None:
    """The Python path the installed hooks run, or None if no veil hook is recorded."""
    hooks = _table(project, "hooks")
    for event in _HOOK_EVENTS:
        for command in _veil_hook_commands(hooks.get(event)):
            try:
                tokens = shlex.split(command)
            except ValueError:
                continue
            if tokens and "/" in tokens[0] and _HOOK_MARK in command:
                return tokens[0]
    return None


def run_probe(python: str) -> tuple[str, bool] | None:
    """Ask `python` where it imports veil from. None if it cannot be run or answers oddly."""
    try:
        done = subprocess.run(  # noqa: S603 - the path comes from the project's own settings
            [python, "-I", "-c", _PROBE_CODE],
            capture_output=True,
            text=True,
            timeout=_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    lines = done.stdout.splitlines()
    if done.returncode != 0 or len(lines) != 2 or lines[1] not in {"True", "False"}:
        return None
    return lines[0], lines[1] == "True"


def import_checks(
    project_dir: Path,
    project: dict[str, Any],
    probe: Callable[[str], tuple[str, bool] | None] = run_probe,
) -> list[Check]:
    """Check the interpreter recorded in the installed hooks, not the one running doctor."""
    python = recorded_interpreter(project)
    if python is None:
        return []
    if not Path(python).is_file():
        return [Check("warn", "the interpreter recorded in the hooks is missing: run install")]
    found = probe(python)
    if found is None:
        return [Check("warn", "the interpreter recorded in the hooks cannot import veil")]
    problems = veil_import_problems(found[0], found[1], project_dir)
    if problems:
        return [
            Check(
                "warn",
                f"veil as the hooks import it {' and '.join(problems)}: the hooks run "
                "unsandboxed, so install the guard from a separate non-editable environment "
                "(`uv tool install`)",
            )
        ]
    return [Check("ok", "the hooks import veil from outside the project, not an editable install")]


def stop_test_command_checks(project_dir: Path) -> list[Check]:
    if load_config(project_dir).test_command is None:
        return [Check("ok", "no test_command: the Stop hook runs no project code")]
    return [
        Check(
            "warn",
            "test_command is set: the Stop hook runs it outside the sandbox, so agent-written "
            "code (a conftest, a test helper) runs with your full access when the agent stops",
        )
    ]


def second_review_checks(project_dir: Path) -> list[Check]:
    from veil.agentguard.second import find_agy

    settings = load_config(project_dir).second_review
    if not settings.enabled:
        return [Check("info", "second-model review is off ([second_review] in the guard config)")]
    agy = find_agy(settings)
    if agy is None:
        return [Check("warn", "second-model review is on but agy is not installed")]
    sent = "diff, requests and final message" if settings.send_task else "diff only"
    return [Check("ok", f"second-model review: {settings.model} via {agy} ({sent})")]


def user_coverage_checks(user: dict[str, Any]) -> list[Check]:
    """Opt-outs in the project settings cover only that project."""
    env = effective_env([user], {})
    if env.get(ALL_TRAFFIC_OFF, "").strip() or all(_truthy(env.get(name)) for name in OPT_OUTS):
        return [Check("ok", "user settings turn telemetry off for every project")]
    return [
        Check(
            "info",
            "projects without agent-guard still send telemetry; "
            "`veil agent-guard telemetry off` turns it off in the user settings",
        )
    ]


def run_doctor(project_dir: Path) -> int:
    user_dir = user_config_dir()
    user = read_settings(user_dir / "settings.json")
    project = read_settings(project_dir / ".claude" / "settings.json")
    local = read_settings(project_dir / ".claude" / "settings.local.json")
    env = effective_env([user, project, local], dict(os.environ))
    cleanup: object = _DEFAULT_CLEANUP_DAYS
    for layer in (user, project, local):
        if "cleanupPeriodDays" in layer:
            cleanup = layer["cleanupPeriodDays"]

    checks = (
        guard_checks(project) + notice_checks(project_dir, project) + privacy_checks(env, cleanup)
    )
    checks += user_coverage_checks(user)
    checks += import_checks(project_dir, project)
    checks += stop_test_command_checks(project_dir)
    checks += second_review_checks(project_dir)
    for check in checks:
        ui.out(f"{check.level:<4}  {check.message}")
    warns = sum(1 for c in checks if c.level == "warn")
    return int(ExitCode.FINDINGS) if warns else int(ExitCode.OK)
