"""`veil` command-line entry point.

`main` hardens the process, dispatches the command and maps every failure to an exit code
(ADR-0027) with a value-free message. Unexpected exceptions show their class name only.
"""

import argparse
import dataclasses
import os
import re
import sys
import time
from collections.abc import Sequence
from pathlib import Path

import veil
from veil import hardening, paths, ui
from veil.errors import Aborted, VeilError
from veil.exitcodes import ExitCode


class _VersionAction(argparse.Action):
    """Like argparse's "version", but only looks the version up when --version is given."""

    def __init__(self, option_strings, dest, **kwargs):
        super().__init__(option_strings, dest, nargs=0, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        ui.out(f"veil {veil.__version__}")
        ui.out(veil.ATTRIBUTION)
        parser.exit()


_REPR = r"""(?:'(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")"""


class _Parser(argparse.ArgumentParser):
    """argparse, minus echoing what was typed: a stray argument can be personal text
    (`veil translate "<your name>"`), and errors land in terminals and logs (sweep 2026-10-26).
    Subcommand parsers inherit this class."""

    def print_help(self, file=None) -> None:
        # The banner: top-level help in a terminal only (never in pipes, hooks or the watcher).
        if self.prog == "veil" and file is None and ui.stdout_is_tty():
            from veil import banner

            ui.out(banner.render(veil.__version__, color=banner.use_color(True)))
        super().print_help(file)

    def error(self, message: str):
        message = re.sub(
            r"unrecognized arguments: .*", "unrecognized arguments (not shown)", message, flags=re.S
        )
        # argparse quotes the value with repr(): '…', or "…" when it holds an apostrophe.
        message = re.sub(rf"invalid choice: {_REPR}", "invalid choice", message)
        message = re.sub(rf"invalid (\S+) value: {_REPR}", r"invalid \1 value", message)
        message = re.sub(
            rf"ignored explicit argument {_REPR}", "ignored explicit argument", message
        )
        message = re.sub(
            r"ambiguous option: .*? could match",
            "ambiguous option, could match",
            message,
            flags=re.S,
        )
        self.print_usage(sys.stderr)
        self.exit(int(ExitCode.USAGE), f"{self.prog}: error: {message}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="veil",
        description="Translate personal information into a consistent fake persona.",
    )
    parser.add_argument("--version", action=_VersionAction, help="show the version and exit")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    for name, help_text in (
        ("translate", "real → fake: translate text from stdin (or --file) to stdout"),
        ("reverse", "HUMAN-ONLY: fake → real (the output contains your real details)"),
        ("audit", "report real details in text by position and field path (exit 1 if any)"),
    ):
        text_cmd = commands.add_parser(name, help=help_text)
        text_cmd.add_argument("--file", type=Path, help="read this file instead of stdin")
        if name == "audit":
            text_cmd.add_argument(
                "--format",
                choices=("text", "json"),
                default="text",
                help="output format (default: text)",
            )

    mac = sys.platform == "darwin"
    for name, help_text in (
        ("proxy", "run the local proxy that hides your details from Claude Code"),
        ("env", 'print the settings that point Claude Code at it: eval "$(veil env)"'),
    ):
        proxy_cmd = commands.add_parser(name, help=help_text)
        proxy_cmd.add_argument("--port", type=_port, default=8787, help="local port (default 8787)")
    passthrough_cmd = commands.add_parser(
        "passthrough",
        help="HUMAN-ONLY: a proxy that sends your real details unchanged "
        "(asks you to type 'passthrough')",
    )
    passthrough_cmd.add_argument(
        "action",
        nargs="?",
        choices=("env",),
        help='print the shell settings for it: eval "$(veil passthrough env)"',
    )
    passthrough_cmd.add_argument(
        "--port", type=_port, default=8788, help="local port (default 8788)"
    )
    passthrough_cmd.add_argument(
        "--for",
        dest="duration",
        metavar="DURATION",
        type=_duration,
        help="stop after this long, e.g. 30m or 2h (1m to 24h)",
    )
    # No options of its own or for Claude Code: a resumed conversation would be sent untranslated.
    commands.add_parser(
        "bypass",
        help="HUMAN-ONLY: start a new Claude Code conversation without the proxy "
        "(asks you to type 'unprotected')",
    )

    if mac:
        for name, help_text, description in (
            (
                "claude",
                "start Claude Code with your details hidden, in a sandbox (one command)",
                "Start the proxy, the sandbox and Claude Code together. Your details are replaced "
                "in everything Claude Code sends. Of your files, it can read only this project. "
                "Put Claude Code's own arguments after --.",
            ),
            (
                "sandbox",
                "the sandbox alone: this project's files and a short list of hosts",
                "Run all of Claude Code inside one sandbox: it can read and change the project, "
                "and reach only the hosts it needs. It hides no details; `veil claude` does both. "
                "Put Claude Code's own arguments after --.",
            ),
        ):
            _add_sandbox_options(commands.add_parser(name, help=help_text, description=description))
        signing = commands.choices["claude"].add_mutually_exclusive_group()
        signing.add_argument(
            "--sign-in", action="store_true", help="sign in to Claude for all projects, and stop"
        )
        signing.add_argument(
            "--sign-out", action="store_true", help="delete the saved sign-in, and stop"
        )

    clip = commands.add_parser("clip", help="sanitize or restore the clipboard (plain text only)")
    clip_commands = clip.add_subparsers(dest="clip_command", metavar="SUBCOMMAND")
    for name, help_text in (
        ("sanitize", "real → fake: the clipboard, in place, as plain text only"),
        (
            "from-selection",
            "no-op on macOS (no PRIMARY selection)"
            if mac
            else "real → fake: the highlighted text (PRIMARY) into the clipboard",
        ),
        ("restore", "HUMAN-ONLY: fake → real in the clipboard; run again to switch back to fake"),
        (
            "paste",
            "sanitize the clipboard, then paste it into the focused window "
            f"({'Option+V' if mac else 'Alt+V'})",
        ),
    ):
        clip_cmd = clip_commands.add_parser(name, help=help_text)
        clip_cmd.add_argument(
            "--no-notify",
            action="store_true",
            help="no desktop notification (stderr only); a sensitive detail is then asked "
            "about in the terminal, or denied without one",
        )

    toggle_key = "Control+Option+K" if mac else "Meta+Alt+K"
    on = commands.add_parser("on", help=f"veil ON: every copy is sanitized ({toggle_key})")
    off = commands.add_parser(
        "off",
        help="HUMAN-ONLY: veil OFF: copy and paste are normal (asks you to type 'off')",
    )
    toggle = commands.add_parser(
        "toggle", help="ON if off; OFF if on (HUMAN-ONLY: asks for confirmation)"
    )
    for cmd in (off, toggle):
        cmd.add_argument(
            "--from-hotkey",
            action="store_true",
            help="confirm switching OFF with one click in a notification instead of the "
            "terminal (for the hotkey); no click within 30 s = veil stays ON",
        )
    for cmd in (on, toggle):
        cmd.add_argument(
            "--for",
            dest="duration",
            type=_duration,
            metavar="DURATION",
            help="switch OFF by itself after this long (e.g. 30m, 2h; up to 24h)",
        )
    commands.add_parser("status", help="ON or OFF (exit 0 = on, 3 = off)")
    commands.add_parser(
        "menubar",
        help="macOS: show ON / OFF status and toggle in the menu bar" if mac else argparse.SUPPRESS,
    )
    timer = commands.add_parser("kill-switch-timer")  # run by systemd timers; not listed
    timer.add_argument("event", choices=("expire", "remind", "stopped", "check"))

    shortcuts = commands.add_parser(
        "install-shortcuts",
        help=(
            "export Shortcuts.app workflows & print hotkeys (Control+Option+V/E/K, Option+V)"
            if mac
            else "KDE Plasma: set up the hotkeys (Meta+Alt+V/C/E/K, Alt+V, Alt+Shift+V)"
        ),
    )
    shortcuts.add_argument(
        "--key",
        action="append",
        default=[],
        metavar="NAME=KEYS",
        help=(
            "use another key, e.g. --key restore=Meta+Alt+X (shown as Control+Option+X; "
            "names: sanitize, restore, toggle, paste; repeatable)"
            if mac
            else "use another key, e.g. --key restore=Meta+Alt+X (names: sanitize, "
            "from-selection, restore, toggle, paste, paste-terminal; repeatable)"
        ),
    )
    shortcuts.add_argument(
        "--open",
        action="store_true",
        dest="open_files",
        help="macOS: open the exported .shortcut files in Shortcuts.app to import them",
    )
    shortcuts.add_argument(
        "--sign",
        action="store_true",
        help=(
            "macOS: sign the exported workflows with `shortcuts sign --mode anyone`; this "
            "contacts Apple's signing servers and sends them the workflow (off by default)"
        ),
    )
    mode = shortcuts.add_mutually_exclusive_group()
    mode.add_argument("--remove", action="store_true", help="remove veil's hotkeys again")
    mode.add_argument(
        "--print", action="store_true", help="only print the manual steps; change nothing"
    )
    mode.add_argument(
        "--status",
        action="store_true",
        help="show which shortcuts are installed / exported (read-only)",
    )

    paste = clip_commands.choices["paste"]
    paste.add_argument(
        "--terminal",
        action="store_true",
        help="no effect on macOS (terminals paste with Cmd+V too)"
        if mac
        else "paste with Ctrl+Shift+V (terminals)",
    )
    # Run by the copy watcher after every clipboard change (veil ON; ADR-0031): not listed.
    clip_commands.choices["sanitize"].add_argument(
        "--auto", action="store_true", help=argparse.SUPPRESS
    )
    clip_commands.add_parser("watch")  # the veil-watch service's command; not listed

    persona = commands.add_parser("persona", help="manage your persona")
    persona_commands = persona.add_subparsers(dest="persona_command", metavar="SUBCOMMAND")
    check = persona_commands.add_parser(
        "check",
        help="validate a persona (reports field paths only, never values)",
    )
    check.add_argument(
        "--file", type=Path, help="check a plaintext persona YAML file instead of the encrypted one"
    )
    check.add_argument("--strict", action="store_true", help="treat warnings as errors")
    check.add_argument("--format", choices=("text", "json"), default="text")

    imp = persona_commands.add_parser(
        "import",
        help="validate and encrypt a persona file (the file itself is left in place)",
    )
    imp.add_argument("file", type=Path, help="the plaintext persona YAML file")
    imp.add_argument(
        "--replace", action="store_true", help="overwrite an existing encrypted persona"
    )
    imp.add_argument(
        "--key-backend",
        # v0.1 offers the desktop keyring only (board Q4). Passphrase mode exists in the code and
        # is tested, but needs a GUI prompt before it can work with hotkeys (ADR-0025 amendment).
        choices=("keyring",),
        help="where to keep the key on first import (v0.1: keyring only)",
    )
    imp.add_argument(
        "--shred",
        action="store_true",
        help="afterwards overwrite and delete the plaintext file (asks you to type 'shred')",
    )

    persona_commands.add_parser(
        "status", help="safe diagnostics: store, key, runtime dir, swap (no values)"
    )

    edit = persona_commands.add_parser(
        "edit",
        help="HUMAN-ONLY: edit the encrypted persona in a hardened editor (shows real values)",
    )
    edit.add_argument(
        "--allow-unknown-editor",
        action="store_true",
        help="allow an editor veil cannot harden (it may leave copies outside the session)",
    )
    drafts = edit.add_mutually_exclusive_group()
    drafts.add_argument(
        "--resume-draft",
        action="store_true",
        help="continue the encrypted draft of an unsaved edit",
    )
    drafts.add_argument(
        "--discard-draft", action="store_true", help="delete the encrypted draft, then edit"
    )

    agent_guard = commands.add_parser(
        "agent-guard",
        help="protect tests, checks and ML evaluation code from coding-agent tampering",
    )
    ag_commands = agent_guard.add_subparsers(dest="agent_guard_command", metavar="SUBCOMMAND")

    ag_install = ag_commands.add_parser(
        "install", help="merge guard rules and hooks into .claude/settings.json"
    )
    ag_install.add_argument(
        "--project", type=Path, default=None, metavar="DIR", help="project directory (default: cwd)"
    )
    ag_install_mode = ag_install.add_mutually_exclusive_group()
    ag_install_mode.add_argument(
        "--block", action="store_true", help="hard-block protected actions (default)"
    )
    ag_install_mode.add_argument(
        "--warn", action="store_true", help="ask for confirmation instead of blocking"
    )
    ag_install.add_argument(
        "--print", action="store_true", help="print the merged JSON without writing"
    )
    ag_install.add_argument(
        "--notice",
        action=argparse.BooleanOptionalAction,
        default=False,
        help="also write the veil notice block into CLAUDE.md and AGENTS.md (default: off)",
    )
    ag_install.add_argument(
        "--allow-editable",
        action="store_true",
        help="install even if veil is an editable install or imported from inside the project "
        "(unsafe: the agent can edit code the hooks run outside the sandbox)",
    )

    ag_uninstall = ag_commands.add_parser(
        "uninstall", help="remove what install added: hooks, recorded settings, notice blocks"
    )
    ag_uninstall.add_argument(
        "--project", type=Path, default=None, metavar="DIR", help="project directory (default: cwd)"
    )

    project_help = "one project only (default: every project, through your Claude user settings)"
    ag_telemetry = ag_commands.add_parser(
        "telemetry",
        help="turn Claude Code's telemetry, error reports and feedback uploads off or on",
        description="Claude Code sends usage metrics, error reports and (on request) "
        "transcripts to Anthropic and its vendors. `off` turns that off for every project, "
        "or for one with --project; `on` undoes exactly what `off` changed.",
    )
    tel_commands = ag_telemetry.add_subparsers(dest="telemetry_command", metavar="ACTION")
    tel_off = tel_commands.add_parser("off", help="turn telemetry off")
    tel_off.add_argument("--project", type=Path, default=None, metavar="DIR", help=project_help)
    tel_on = tel_commands.add_parser("on", help="undo `telemetry off`")
    tel_on.add_argument("--project", type=Path, default=None, metavar="DIR", help=project_help)
    tel_status = tel_commands.add_parser(
        "status", help="show each settings layer and what Claude Code sends"
    )
    tel_status.add_argument(
        "--project", type=Path, default=None, metavar="DIR", help="project directory (default: cwd)"
    )

    ag_hook = ag_commands.add_parser(
        "hook", help="Claude Code hook entry points (prompt, pre, post, stop, session-start)"
    )
    ag_hook_commands = ag_hook.add_subparsers(dest="hook_command", metavar="HOOK")
    ag_hook_pre = ag_hook_commands.add_parser("pre", help="PreToolUse hook")
    ag_pre_mode = ag_hook_pre.add_mutually_exclusive_group()
    ag_pre_mode.add_argument("--block", action="store_true", help="hard-block (default)")
    ag_pre_mode.add_argument("--warn", action="store_true", help="return ask decision")
    ag_hook_commands.add_parser("prompt", help="UserPromptSubmit hook (snapshots the work tree)")
    ag_hook_commands.add_parser("post", help="PostToolUse audit log hook")
    ag_hook_commands.add_parser("stop", help="Stop hook (diff review and test_command check)")
    ag_hook_commands.add_parser("session-start", help="SessionStart hook (injects veil notice)")

    ag_snapshots = ag_commands.add_parser(
        "snapshots",
        help="list, compare or restore the snapshots taken while an agent works",
        description="The hooks snapshot tracked and untracked files at each prompt and before a "
        "risky command. Files git ignores are not in a snapshot. Without an action: list them.",
    )
    snap_commands = ag_snapshots.add_subparsers(dest="snapshots_command", metavar="ACTION")
    snap_diff = snap_commands.add_parser("diff", help="what changed since a snapshot")
    snap_diff.add_argument("id", help="snapshot id from the list")
    snap_diff.add_argument("--patch", action="store_true", help="show the changed lines too")
    snap_restore = snap_commands.add_parser(
        "restore", help="write files back as they were (files made since then stay)"
    )
    snap_restore.add_argument("id", help="snapshot id from the list")
    snap_restore.add_argument("paths", nargs="*", metavar="PATH", help="default: every file")

    ag_review = ag_commands.add_parser(
        "review", help="scan git diff for test, check, ML, security or guard tampering"
    )
    ag_review.add_argument(
        "--base", metavar="REF", default=None, help="base git ref (default: merge-base or HEAD~1)"
    )
    ag_review.add_argument("--json", action="store_true", help="emit findings as JSON")
    ag_review.add_argument(
        "--notify", action="store_true", help="send desktop notification on high findings"
    )
    ag_review.add_argument(
        "--second",
        action="store_true",
        help="also ask a second model (Antigravity agy, [second_review] settings) to review",
    )
    ag_review.add_argument(
        "--task", metavar="TEXT", default=None, help="with --second: what the change should do"
    )

    ag_commands.add_parser(
        "doctor",
        help="check the guard, Claude Code telemetry opt-outs, transcript retention and agy",
    )
    return parser


def _add_sandbox_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--project", type=Path, default=Path(), metavar="DIR", help="default: this directory"
    )
    parser.add_argument(
        "--allow-host", action="append", default=[], metavar="HOST", help="e.g. pypi.org"
    )
    for name in ("read", "write"):
        parser.add_argument(
            f"--{name}",
            action="append",
            default=[],
            type=Path,
            metavar="PATH",
            help=f"also {'readable' if name == 'read' else 'writable'}",
        )
    parser.add_argument(
        "--allow-repos",
        action="store_true",
        help="let commands create git repositories in the temporary directory (see the docs)",
    )
    parser.add_argument(
        "--check", action="store_true", help="try to get out, show what was blocked, and stop"
    )
    parser.add_argument("arguments", nargs="*", metavar="-- ARG", help="for Claude Code")


_umask_at_start: int | None = None  # the user's own, for the commands that start Claude Code


def main(argv: Sequence[str] | None = None) -> int:
    global _umask_at_start
    _umask_at_start = os.umask(0o077)
    os.umask(_umask_at_start)
    # First: hardening, parser construction and lazy imports can all fail before `run` can report
    # an error; a plain traceback could quote personal data (#38). The hooks stay installed for the
    # rest of the process: an error during interpreter shutdown must be redacted too.
    hardening.install_exception_hooks()
    report = hardening.apply()
    if not report.complete:
        # Never silent. Not enforced: decrypting commands still run (a warning only); refusing
        # them is TODO-later (sweep 2026-10-26 found the old comment claimed otherwise).
        ui.err(
            "veil: warning: process hardening incomplete "
            f"(umask={report.umask_set}, core_dumps_off={report.core_dumps_disabled}, "
            f"non_dumpable={report.non_dumpable})"
        )
    try:
        return run(argv)
    except VeilError as error:
        ui.report_error(error)
        return int(error.exit_code)
    except KeyboardInterrupt:
        ui.err("veil: interrupted")
        return int(ExitCode.INTERRUPTED)
    except Exception as exc:  # noqa: BLE001 - last line of defence: never print exception text
        ui.report_internal_error(type(exc))
        return int(ExitCode.INTERNAL)


def run(argv: Sequence[str] | None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in ("translate", "reverse", "audit"):
        return _text_command(args)
    if args.command in ("proxy", "env"):
        return _proxy_command(args)
    if args.command in ("claude", "sandbox"):
        return _sandbox_command(args)
    if args.command == "passthrough":
        return _passthrough_command(args)
    if args.command == "bypass":
        from veil.proxy import bypass

        return bypass.launch(umask=_umask_at_start)
    if args.command == "install-shortcuts":
        return _shortcuts_command(args)
    if args.command == "menubar":
        from veil.clip import menubar

        menubar.run()
        return int(ExitCode.OK)
    if args.command in ("on", "off", "toggle", "status", "kill-switch-timer"):
        return _switch_command(args)
    if args.command == "clip" and args.clip_command:
        return _clip_command(args)
    if args.command == "clip":
        parser.parse_args(["clip", "--help"])
    if args.command == "persona" and args.persona_command == "check":
        return _persona_check(args)
    if args.command == "persona" and args.persona_command == "import":
        return _persona_import(args)
    if args.command == "persona" and args.persona_command == "status":
        return _persona_status()
    if args.command == "persona" and args.persona_command == "edit":
        return _persona_edit(args)
    if args.command == "persona":
        parser.parse_args(["persona", "--help"])
    if args.command == "agent-guard" and args.agent_guard_command:
        return _agent_guard_command(args, parser)
    if args.command == "agent-guard":
        parser.parse_args(["agent-guard", "--help"])
    parser.print_help()
    return int(ExitCode.OK)


def _telemetry_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    from veil.agentguard import telemetry

    if args.telemetry_command == "off":
        if args.project is not None:
            return telemetry.off_in_project(args.project)
        return telemetry.off_everywhere()
    if args.telemetry_command == "on":
        if args.project is not None:
            return telemetry.on_in_project(args.project)
        return telemetry.on_everywhere()
    if args.telemetry_command == "status":
        project = args.project if args.project is not None else Path.cwd()
        return telemetry.status(project, dict(os.environ))
    parser.parse_args(["agent-guard", "telemetry", "--help"])
    return int(ExitCode.USAGE)


def _agent_guard_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    if args.agent_guard_command == "install":
        from veil.agentguard.install import install_settings

        project = args.project if args.project is not None else Path.cwd()
        return install_settings(
            project,
            warn=args.warn,
            print_only=args.print,
            notice=args.notice,
            allow_editable=args.allow_editable,
        )
    if args.agent_guard_command == "uninstall":
        from veil.agentguard.install import uninstall_settings

        project = args.project if args.project is not None else Path.cwd()
        return uninstall_settings(project)
    if args.agent_guard_command == "telemetry":
        return _telemetry_command(args, parser)
    if args.agent_guard_command == "hook":
        if args.hook_command == "pre":
            from veil.agentguard.hook import run_pre

            return run_pre(warn=args.warn)
        if args.hook_command == "prompt":
            from veil.agentguard.hook import run_prompt

            return run_prompt()
        if args.hook_command == "post":
            from veil.agentguard.hook import run_post

            return run_post()
        if args.hook_command == "stop":
            from veil.agentguard.hook import run_stop

            return run_stop()
        if args.hook_command == "session-start":
            from veil.agentguard.hook import run_session_start

            return run_session_start()
        parser.parse_args(["agent-guard", "hook", "--help"])
    if args.agent_guard_command == "snapshots":
        from veil.agentguard import snapshot

        if args.snapshots_command == "diff":
            return snapshot.run_diff(Path.cwd(), args.id, patch=args.patch)
        if args.snapshots_command == "restore":
            return snapshot.run_restore(Path.cwd(), args.id, args.paths)
        return snapshot.run_list(Path.cwd())
    if args.agent_guard_command == "review":
        from veil.agentguard.review import run_review

        if args.task is not None and not args.second:
            parser.error("--task needs --second")
        return run_review(
            Path.cwd(),
            base=args.base,
            as_json=args.json,
            notify_user=args.notify,
            second=args.second,
            task=args.task,
        )
    if args.agent_guard_command == "doctor":
        from veil.agentguard.doctor import run_doctor

        return run_doctor(Path.cwd())
    return int(ExitCode.OK)


def _persona_check(args: argparse.Namespace) -> int:
    # Imported lazily: keeps `veil --version` and the hotkey path fast.
    from veil.persona.check import check_file, check_store

    if args.file is not None:
        return check_file(args.file, strict=args.strict, fmt=args.format)
    keystore, store = _stores()
    return check_store(
        keystore, store, ask_passphrase=_ask_passphrase, strict=args.strict, fmt=args.format
    )


def _persona_import(args: argparse.Namespace) -> int:
    from veil.crypto.keystore import KeyBackend
    from veil.persona.importer import SHRED_WORD, Prompts, import_persona

    keystore, store = _stores()
    prompts = Prompts(
        passphrase=_ask_passphrase,
        new_passphrase=lambda: ui.new_secret("New passphrase for the veil key"),
        confirm_shred=lambda: ui.confirm_typed(
            "Overwrite and delete the plaintext persona file?", SHRED_WORD
        ),
    )
    result = import_persona(
        args.file,
        keystore=keystore,
        store=store,
        prompts=prompts,
        replace=args.replace,
        backend=KeyBackend(args.key_backend) if args.key_backend else None,
        shred=args.shred,
    )
    key = f"; new key stored ({result.created_key.value})" if result.created_key else ""
    action = "replaced" if result.replaced else "imported"
    ui.out(f"veil: persona {action} and encrypted ({result.warnings} warning(s)){key}")
    _prewarm(keystore, store)
    return int(ExitCode.OK)


def _persona_status() -> int:
    from veil.persona.status import persona_status

    keystore, store = _stores()
    return persona_status(keystore, store)


def _persona_edit(args: argparse.Namespace) -> int:
    from veil.persona.edit import edit_persona

    keystore, store = _stores()
    result = edit_persona(
        keystore=keystore,
        store=store,
        ask_passphrase=_ask_passphrase,
        allow_unknown_editor=args.allow_unknown_editor,
        resume_draft=args.resume_draft,
        discard_draft=args.discard_draft,
    )
    if result.saved:
        ui.out(f"veil: persona saved and encrypted ({result.warnings} warning(s))")
        _prewarm(keystore, store)
    return int(ExitCode.OK)


def _prewarm(keystore, store) -> None:
    """Build the lexicon cache now (ADR-0029), so the next translate is warm.

    Best effort and silent: the store lock is already released, nothing is printed, and any
    failure (locked wallet, passphrase mode without a prompt, full disk) just leaves the cache
    to be built on the next translate.
    """
    from veil.engine.load import load_engine

    try:
        load_engine(keystore, store)
    except Exception:  # noqa: BLE001 - an optimization must never turn a success into a failure
        return


def _text_command(args: argparse.Namespace) -> int:
    from veil import textcmd
    from veil.engine.load import load_engine

    def load():
        keystore, store = _stores()
        return load_engine(keystore, store, ask_passphrase=_ask_passphrase)

    if args.command == "audit":
        return textcmd.audit(load, args.file, fmt=args.format)
    command = {"translate": textcmd.translate, "reverse": textcmd.reverse}
    return command[args.command](load, args.file)


def _port(text: str) -> int:
    port = int(text)
    if not 1024 <= port <= 65535:
        raise ValueError
    return port


def _proxy_command(args: argparse.Namespace) -> int:
    from veil.proxy import command

    config = paths.config_dir()
    if args.command == "env":
        return command.env(config, port=args.port)
    return command.serve(config, paths.data_dir(), port=args.port, ask_passphrase=_ask_passphrase)


def _sandbox_command(args: argparse.Namespace) -> int:
    options = {
        "hosts": args.allow_host,
        "read": args.read,
        "write": args.write,
        "repos": args.allow_repos,
        "only_check": args.check,
        "umask": _umask_at_start,
    }
    if args.command == "sandbox":
        from veil import sandbox

        return sandbox.run(args.project, args.arguments, **options)
    from veil import launch

    config = paths.config_dir()
    if args.sign_in:
        return launch.sign_in(config, ask_passphrase=_ask_passphrase)
    if args.sign_out:
        return launch.sign_out(config)
    return launch.run(
        args.project,
        args.arguments,
        config=config,
        data=paths.data_dir(),
        ask_passphrase=_ask_passphrase,
        **options,
    )


def _passthrough_command(args: argparse.Namespace) -> int:
    from veil.proxy import passthrough

    config = paths.config_dir()
    if args.action != "env":
        return passthrough.serve(config, port=args.port, duration=args.duration)
    if args.duration is not None:
        raise VeilError("--for belongs to `veil passthrough`, not to env", exit_code=ExitCode.USAGE)
    return passthrough.env(config, port=args.port)


def _duration(text: str):
    from veil.killswitch import parse_duration

    try:
        return parse_duration(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _switch_command(args: argparse.Namespace) -> int:
    """veil ON / OFF (ADR-0031): ON = the copy watcher sanitizes every copy. Switching OFF is a
    human decision: a typed 'off' at a terminal, or one click from the hotkey."""
    from veil import killswitch
    from veil.clip import notify

    config, now = paths.config_dir(), killswitch.utc_now()
    watcher = killswitch.detect_watcher()
    reading = killswitch.read(config, watcher)
    if reading.problem:
        ui.err(f"veil: warning: {reading.problem}")
    if args.command == "status":
        ui.out(killswitch.status_line(reading, now))
        from veil.proxy import probe

        for line in probe.status_lines():
            ui.out(line)
        if reading.switch.on and not reading.watching and not reading.switch.expired(now):
            # Switched ON, but nothing is sanitizing (a crashed or throttled watcher).
            down = killswitch.down_message()
            ui.err(f"veil: warning: {down.summary}. {down.body}")
        return int(ExitCode.OK if reading.is_on(now) else ExitCode.OFF)
    timers = killswitch.detect_timers()
    if args.command == "kill-switch-timer":
        message = killswitch.on_timer(args.event, config, watcher, timers, now)
        if message is not None:
            notify.detect().notify(message)
        return int(ExitCode.OK)
    turn_on = args.command == "on" or (args.command == "toggle" and not reading.watching)
    if turn_on:
        switch, scheduled = killswitch.switch_on(
            config, watcher, timers, now, getattr(args, "duration", None)
        )
        ui.out(killswitch.status_line(killswitch.Reading(switch, True), now))
        if not scheduled:
            ui.err(
                "veil: warning: couldn't schedule the end-time timer; the first copy after the "
                "end time switches veil OFF"
            )
        notify.detect().notify(killswitch.on_message(switch, now))
        return int(ExitCode.OK)
    if not reading.watching and not reading.switch.on:
        ui.out("veil: OFF (it already was)")
        return int(ExitCode.OK)
    if args.from_hotkey:
        # A click in a notification: a person at the desktop (ADR-0018). An agent running this
        # only pops up the question; it can't click it.
        choose = killswitch.detect_chooser()
        if choose is None:
            raise Aborted("can't ask for confirmation (notify-send is missing); veil stays ON")
        if not killswitch.confirm_by_notification(choose):
            raise Aborted("not switched off (Switch OFF wasn't clicked); veil stays ON")
    elif not ui.confirm_typed("Switch veil OFF? Copies won't be sanitized any more.", "off"):
        raise Aborted("not switched off (confirmation not given); veil stays ON")
    killswitch.switch_off(config, watcher, timers)
    ui.out("veil: OFF, copy and paste are normal")
    notify.detect().notify(killswitch.off_message())
    return int(ExitCode.OK)


def _shortcuts_command(args: argparse.Namespace) -> int:
    """KDE Plasma 6 hotkeys (spec §4.1, ADR-0023 amendment 3)."""
    from veil import shortcuts

    overrides = {}
    for item in args.key:
        name, sep, keys = item.partition("=")
        if not sep or not keys.strip():
            raise VeilError(
                "--key needs NAME=KEYS, e.g. restore=Meta+Alt+E", exit_code=ExitCode.USAGE
            )
        overrides[name.strip()] = keys
    try:
        chosen = shortcuts.with_keys(overrides)
    except (ValueError, KeyError) as exc:
        raise VeilError(f"--key: {exc}", exit_code=ExitCode.USAGE) from None
    if args.print:
        for line in shortcuts.manual_steps(chosen=chosen):
            ui.out(line)
        return int(ExitCode.OK)
    if sys.platform == "darwin":
        return _macos_shortcuts_command(args, chosen, shortcuts)
    bus = shortcuts.JeepneyShortcuts() if os.environ.get("DBUS_SESSION_BUS_ADDRESS") else None
    try:
        if bus is not None and not _bus_running(bus):
            bus.close()
            bus = None
        if args.status:
            rows = shortcuts.status(bus)
            for row in rows:
                live = ", ".join(row.live_keys) or "none"
                state = "ok" if row.ok else "NOT WORKING"
                ui.out(
                    f"  {row.shortcut.name:<15} file: {row.file_keys or 'missing':<11} "
                    f"KDE: {live:<11} {state}"
                )
            if bus is None:
                ui.err("veil: KDE's shortcut service isn't reachable; only files were checked")
            return int(ExitCode.OK if all(r.ok for r in rows) else ExitCode.FINDINGS)
        rebuild = shortcuts.kbuildsycoca()
        if args.remove:
            shortcuts.remove(bus, rebuild)
            ui.out("veil: hotkeys removed")
            return int(ExitCode.OK)
        if bus is None:
            ui.err(
                "veil: KDE's shortcut service isn't running (not a Plasma session?). "
                "Set them up by hand:"
            )
            for line in shortcuts.manual_steps(chosen=chosen):
                ui.err(line)
            return int(ExitCode.UNSAFE_ENVIRONMENT)
        reports = shortcuts.install(bus, rebuild, chosen=chosen)
    finally:
        if bus is not None:
            bus.close()
    for report in reports:
        ui.out(f"  {report.shortcut.keys:<11} {report.result.value:<18} {report.shortcut.title}")
    missing = [r for r in reports if r.result is not shortcuts.Result.INSTALLED]
    if missing:
        ui.err(
            f"veil: {len(missing)} hotkey(s) not set up. Choose another key with "
            "`veil install-shortcuts --key NAME=KEYS` (e.g. --key restore=Meta+Alt+E), "
            "or add them by hand (`veil install-shortcuts --print`)."
        )
        return int(ExitCode.FINDINGS)
    return int(ExitCode.OK)


def _macos_shortcuts_command(args: argparse.Namespace, chosen, shortcuts) -> int:
    if args.remove:
        removed = shortcuts.remove_macos_shortcuts(chosen=chosen)
        ui.out(f"veil: removed {len(removed)} exported shortcut file(s)")
        if removed:
            ui.out("Shortcuts already imported stay in Shortcuts.app; delete them there.")
        return int(ExitCode.OK)
    if args.status:
        folder = shortcuts.macos_shortcuts_dir()
        installed_names = shortcuts.macos_installed_names()
        all_ok = True
        for s in chosen:
            if s.name not in shortcuts.MACOS_SHORTCUTS:
                continue
            path = folder / shortcuts.shortcut_filename(s)
            exported = path.is_file()
            in_app = (
                "in Shortcuts.app"
                if installed_names is not None and f"veil-{s.name}" in installed_names
                else "exported"
                if exported
                else "missing"
            )
            if not exported:
                all_ok = False
            ui.out(f"  {s.name:<10} {shortcuts.macos_keys(s.keys):<20} {in_app}")
        return int(ExitCode.OK if all_ok else ExitCode.FINDINGS)
    exports = shortcuts.export_macos_shortcuts(chosen=chosen, sign=args.sign)
    ui.out("Exported Shortcuts.app workflows to veil's data folder:")
    for item in exports:
        badge = "signed" if item.signed else "unsigned"
        ui.out(f"  {shortcuts.macos_keys(item.shortcut.keys):<20} {item.path.name} ({badge})")
    if args.open_files:
        shortcuts.open_macos_shortcuts([item.path for item in exports])
    else:
        ui.out(
            "Run `veil install-shortcuts --open` (or open the .shortcut files) to import them "
            "into Shortcuts.app, then assign each keyboard shortcut in Shortcut Details."
        )
    return int(ExitCode.OK)


def _bus_running(bus) -> bool:
    try:
        return bus.running()
    except Exception:  # noqa: BLE001 - no usable session bus
        return False


def _execute_clip(
    clip_command: str,
    *,
    auto: bool = False,
    no_notify: bool = False,
    terminal: bool = False,
    started: float | None = None,
) -> int:
    from veil.clip import commands, history, messages, notify
    from veil.clip.io import detect
    from veil.engine.load import load_engine
    from veil.errors import ClipboardTimeoutError
    from veil.timing import STAGES

    if started is None:
        started = time.monotonic()

    def load():
        keystore, store = _stores()
        return load_engine(keystore, store, ask_passphrase=_ask_passphrase)

    board = None
    forget = None
    capture = commands.ReadCapture()
    try:
        board = detect()
        if clip_command == "restore":
            forget = history.detect()  # used only when flipping back, real → fake
            outcome = commands.flip(board, load, _asker(no_notify), forget, capture=capture)
        elif clip_command == "from-selection":
            forget = history.detect()
            outcome = commands.from_selection(
                board, load, _asker(no_notify), forget, capture=capture
            )
        else:  # sanitize, paste
            # No history rebuild inside watcher runs: its re-adds are clipboard changes that
            # would wake the watcher again. Picking an entry from the history while veil is ON
            # is itself a copy, so it gets sanitized anyway (sweep 2026-10-26).
            forget = None if auto else history.detect()
            outcome = commands.sanitize(
                board, load, _asker(no_notify), forget, auto=auto, capture=capture
            )
    except (Exception, KeyboardInterrupt) as error:
        # Fail closed (M2.5, spec §4.4), then let `main` report the error and pick the exit code.
        # A failed restore has nothing to protect; flipping back to fake does. After a read
        # that timed out, which of the two this was is unknown, so clear.
        protect = (
            clip_command != "restore"
            or capture.sanitizing
            or isinstance(error, ClipboardTimeoutError)
        )
        scrub = commands.fail_closed(board) if protect else None
        # The original may still be in Klipper's history (#39). Not in watcher runs (see above).
        forgotten = None
        if forget is not None and not auto and capture.original:
            forgotten = commands.forget_after_error(board, forget, capture.original)
        ui.err(messages.error_line(scrub, forgotten))
        if not no_notify:
            notify.detect().notify(
                messages.error_notification(messages.error_detail(error), scrub, forgotten)
            )
        raise
    if clip_command == "paste":
        from veil.clip import paste

        if paste.should_paste(outcome):
            outcome = dataclasses.replace(
                outcome,
                pasted=paste.inject(
                    paste.chord(terminal), config=paths.config_dir(), started=started
                ),
            )
    for line in messages.stderr_lines(outcome):
        ui.err(line)
    if not no_notify and messages.worth_notifying(outcome, auto=auto):
        notify.detect().notify(messages.notification(outcome))
    if auto:
        _end_if_due(no_notify)
    STAGES.report()
    return int(ExitCode.OK)


def sanitize_auto(*, no_notify: bool = False) -> int:
    """Resident-watcher entry point for auto-sanitizing one clipboard copy without re-parsing
    CLI flags or re-hardening the process."""
    try:
        return _execute_clip("sanitize", auto=True, no_notify=no_notify)
    except VeilError as error:
        ui.report_error(error)
        return int(error.exit_code)
    except KeyboardInterrupt:
        ui.err("veil: interrupted")
        return int(ExitCode.INTERRUPTED)
    except Exception as exc:  # noqa: BLE001 - last line of defence: never print exception text
        ui.report_internal_error(type(exc))
        return int(ExitCode.INTERNAL)


def _clip_command(args: argparse.Namespace) -> int:
    started = time.monotonic()  # ≈ the hotkey press (paste waits for its keys to be up)
    from veil.clip import watch

    if args.clip_command == "watch":
        watch.run()  # replaces this process with wl-paste --watch (or runs macwatch on macOS)
        return int(ExitCode.OK)  # only when execv is faked (tests)

    auto = args.clip_command == "sanitize" and args.auto
    if auto:
        watch.drain_stdin()
    return _execute_clip(
        args.clip_command,
        auto=auto,
        no_notify=args.no_notify,
        terminal=getattr(args, "terminal", False),
        started=started,
    )


def _end_if_due(no_notify: bool) -> None:
    """After a watcher run: if the ON time the user chose is up, switch OFF and say so. The copy
    that triggered this run was still sanitized. The watcher service is stopped last: stopping
    it ends this process too."""
    from veil import killswitch
    from veil.clip import notify

    config = paths.config_dir()
    switch, _ = killswitch.read_switch(config)
    if not switch.expired(killswitch.utc_now()):
        return
    killswitch.write(config, killswitch.OFF)
    killswitch.detect_timers().cancel()
    ui.err("veil: OFF (its time is up); copy and paste are normal")
    if not no_notify:
        notify.detect().notify(killswitch.off_message(expired=True))
    killswitch.detect_watcher().stop()


def _asker(no_notify: bool):
    """How to ask before sending a sensitive detail (ADR-0012). No way to ask means Deny."""
    from veil.clip import ask

    if not no_notify:
        return ask.detect()
    if ui.stdin_is_tty() and ui.stdout_is_tty():
        return ask.TerminalAsker()
    return ask.deny_all


def _stores():
    from veil.crypto.keystore import KeyStore
    from veil.persona.store import PersonaStore

    config = paths.config_dir()
    return KeyStore(config), PersonaStore(config)


def _ask_passphrase() -> str:
    return ui.prompt_secret("Passphrase for the veil key")
