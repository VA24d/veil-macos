# veil agent-guard

Hooks for Claude Code that keep a coding agent away from veil's secrets and flag edits that
make tests, checks or ML evaluation pass without the code working.

## Pick a setup

| You want | Run | Section |
|---|---|---|
| The guard on a project you open with Claude Code | `veil agent-guard install --warn` | [What install changes](#what-install-changes) |
| Claude Code's telemetry off everywhere, with or without the guard | `veil agent-guard telemetry off` | [Telemetry](#telemetry) |

Running Claude Code in a Docker sandbox is optional and done with `sbx` itself; see
[Optional: Docker Sandboxes](#optional-docker-sandboxes-sbx).

```bash
veil agent-guard install --warn       # recommended first step: ask instead of blocking
veil agent-guard install              # strict mode: block protected actions outright
veil agent-guard install --print      # preview the merged settings JSON without writing
veil agent-guard review               # the same diff review, by hand or in CI (--json)
veil agent-guard review --second      # plus the second-model review (off by default; below)
veil agent-guard doctor               # check the guard, telemetry and transcript retention
veil agent-guard uninstall            # undo exactly what install added

veil agent-guard telemetry off        # every project (--project DIR: one project)
veil agent-guard telemetry status     # each settings layer and what Claude Code sends
veil agent-guard telemetry on         # undo exactly what `off` changed
```

## Install it from outside the project

The hooks run unsandboxed, from the project directory, before and after every tool call.
Whatever code they import runs with your full access. So the veil they run must not be code
the agent can edit:

- Install veil for the guard from a separate, non-editable environment, for example
  `uv tool install project-veil`, and run `veil agent-guard install` with that copy. Do not
  run the guard from a checkout the agent works in, and not from an editable install
  (`pip install -e`, `uv sync` in a checkout): the hook would import `cli.py`, `ui.py`,
  `fsutil.py` and the rest from the working tree, and the guard only protects
  `src/veil/agentguard/**`.
- The hook command is `<python> -I -m veil agent-guard hook <event>`. `-I` is Python's
  isolated mode: the current directory is not put on `sys.path` (so a `./veil/__main__.py`
  the agent writes is not picked up) and `PYTHON*` environment variables and the user site
  are ignored. The hook reads no `PYTHON*` variable; `HOME` and `XDG_STATE_HOME` still work.
- `veil agent-guard install` refuses to run when the veil running it is imported from inside
  the project directory or is an editable install (exit code 2). `--allow-editable` installs
  anyway and prints a warning.
- `veil agent-guard doctor` checks the interpreter recorded in the installed hooks: it warns
  if that interpreter is missing, or if the veil it imports is inside the project directory
  or is an editable install.

Start with `veil agent-guard install --warn` when trying the guard on a repository. In
`--warn` mode, pre-tool rule matches prompt Claude Code to ask for your confirmation instead
of silently denying (invalid/unparseable hook input still fails closed), and you can switch
to `veil agent-guard install` once you know the rules fit your workflow.

## What install changes

- `.claude/settings.json`: merges deny rules, the OS sandbox and four hooks into what is
  already there. Your own rules and hooks stay.
  - Sandbox: shell commands run sandboxed, with no unsandboxed escape
    (`allowUnsandboxedCommands: false`). If the sandbox can't start, Claude Code doesn't either
    (`failIfUnavailable: true`). Network only to PyPI and GitHub, and no reads of
    `~/.ssh`, `~/.gnupg`, `~/.config/gh`, the sign-ins of AWS, Azure, Google Cloud, Kubernetes,
    Docker, npm and git (`~/.netrc`, `~/.git-credentials`), the Keychain, or veil's config, encrypted store
    (`~/.local/share/veil`) and runtime directory (`/run/user/*/veil`, where plaintext lives
    on Linux).
  - `disableBypassPermissionsMode`: the agent can't be switched to skip-all-permissions.
- `env`: `DISABLE_TELEMETRY`, `DISABLE_ERROR_REPORTING`,
  `CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY` and `DISABLE_FEEDBACK_COMMAND` set to `1`. Claude Code
  then sends no usage metrics or error reports for the project, doesn't show the session
  survey (whose follow-up question uploads the transcript), and turns off `/feedback`, `/bug`
  and `/share`, which upload the conversation and keep it for 5 years. Auto-update keeps working.
  `DISABLE_TELEMETRY` also stops Claude Code fetching feature flags, which
  [can make Remote Control unavailable](https://code.claude.com/docs/en/data-usage). See
  [Telemetry](#telemetry) for turning these off in every project.
- `.claude/agent-guard.installed.json`: a record of what install added (deny rules, sandbox
  keys, env entries, hooks) and which values it overwrote. `uninstall` reverses exactly
  that. Before it rewrites `.claude/settings.json`, install keeps the old file as
  `settings.json.bak`.
- With `--notice` only: `CLAUDE.md` and `AGENTS.md` get a short block between
  `<!-- veil:begin -->` and `<!-- veil:end -->`. These files are usually tracked, so install
  leaves them alone by default; the SessionStart hook gives the agent the same text
  anyway. The block tells the agent that veil is active, that names and contact details may
  be pseudonyms to keep as they are, and not to ask for real ones, run veil, or read the
  clipboard. Re-installing replaces the block; the rest of the file is untouched. A new
  `AGENTS.md` is created with mode 0644; existing files keep their mode.
- The hooks call the interpreter that ran `install` by absolute path, in isolated mode, so
  they work when `veil` is not on PATH. If the pre-tool hook can't start, it blocks.

## What is sent where

| Feature | Sends anything? | Destination and contents |
|---|---|---|
| `install` / hooks / `review` | **Local only** | Never leaves your machine. Writes `.claude/settings.json`, its manifest and backup (and `CLAUDE.md` / `AGENTS.md` with `--notice`), and logs locally (`~/Library/Logs/veil/` on macOS, `~/.local/state/veil/` on Linux). |
| Telemetry opt-outs in `env` | **Reduces uploads** | Turns off Claude Code metrics, error reports, session surveys, `/feedback` / `/bug` / `/share` transcript uploads, for the project or (`telemetry off`) for every project. |
| `[second_review]` / `--second` | **Off by default** | Only when configured in `.veil-agent-guard.toml` or invoked with `--second`: sends the redacted `git diff` (and typed session requests / final reply when `send_task = true`) to Gemini via `agy`. |

## Uninstalling cleanly

```bash
veil agent-guard uninstall            # or --project /path/to/repo
```

- Removes all veil `SessionStart`, `PreToolUse`, `PostToolUse` and `Stop` hook entries from
  `.claude/settings.json` while leaving your own hooks intact.
- Reads `.claude/agent-guard.installed.json` and removes exactly the deny and ask rules,
  sandbox keys and env entries install added, and puts back values it overwrote. Anything you
  added yourself stays. Without the manifest (deleted, or installed by an older version),
  only the hooks are removed and it says so.
- Removes the `<!-- veil:begin --> ... <!-- veil:end -->` notice block from `CLAUDE.md` and
  `AGENTS.md` if present (and deletes those files if they become empty).

## Telemetry

Claude Code sends usage metrics and error reports to Anthropic's vendors, shows surveys, and
uploads a conversation when you use `/feedback`, `/bug` or `/share`. `install` turns these off
for the project it guards. To turn them off for every project, guarded or not:

```bash
veil agent-guard telemetry off                  # user settings: every project
veil agent-guard telemetry off --project DIR    # one project's settings only (no hooks)
veil agent-guard telemetry status               # what each settings layer says, and the result
veil agent-guard telemetry on                   # put the user settings back (--project DIR too)
```

- `off` writes the four variables listed under [What install changes](#what-install-changes)
  into Claude Code's user settings, `~/.claude/settings.json` (or
  `$CLAUDE_CONFIG_DIR/settings.json`). Only `env` is touched, and a missing `~/.claude` is
  created private.
- What it added and the values it replaced are recorded in `veil-agent-guard.installed.json`
  next to the settings file; `on` puts back exactly that, so a setting you had before stays.
- The user settings cover projects Claude Code hasn't been told to trust yet: Claude Code
  holds most of a project's own `env` until you trust the folder.
- `--project DIR` writes the same `env` into that project's `.claude/settings.json`, with no
  hooks or permissions. `on --project DIR` takes back only those entries and leaves the guard
  in place if it is installed.
- `status` lists each layer (every project, this project, this project's local settings,
  your shell), then what Claude Code does with them all combined. It exits 1 while
  something is still sent.
- Remote Control can become unavailable while telemetry is off, because `DISABLE_TELEMETRY` also
  stops Claude Code fetching feature flags. If you need Remote Control, run `telemetry on`.
- veil leaves `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` alone, because it also stops
  auto-update and plugin auto-update. If you set it yourself, `status` and `doctor` count it:
  Claude Code treats any non-empty value as on, `0` and `false` included.

## Optional: Docker Sandboxes (`sbx`)

veil doesn't need this. If you already use [Docker Sandboxes](https://docs.docker.com/sandboxes/),
Claude Code runs in a microVM that sees only the project, and its outbound traffic goes
through a deny-by-default proxy. veil has no `sbx` command; the steps below use `sbx` itself.

```bash
veil agent-guard telemetry off --project .   # a sandbox reads the project's settings, not ~/.claude
sbx policy deny network http-intake.logs.us5.datadoghq.com   # usage metrics
sbx policy deny network browser-intake-us5-datadoghq.com     # error reports
sbx run claude .
```

- The two hosts are the telemetry endpoints in
  [Claude Code's network list](https://code.claude.com/docs/en/network-config). A deny rule
  wins over any allow rule, so the block holds under every sbx preset. Add `--sandbox NAME` to
  limit a rule to one sandbox.
- Don't install the guard in a project you run in a sandbox. The hooks start your host's
  Python by absolute path, which the sandbox doesn't have, so the pre-tool hook would block
  every tool call. Run `veil agent-guard uninstall` first.
- `sbx policy log` shows whether Claude Code tried to reach a denied host.
  `sbx policy rm network --resource HOST` takes a rule out again.
- If your organisation manages sandbox policy, local rules are inactive; ask the admin to deny
  the two hosts.

## The hooks

| Hook | When | What it does |
|---|---|---|
| SessionStart | session start | adds the veil notice to the agent's context |
| UserPromptSubmit | when you send a prompt | takes a snapshot of the working tree (below) |
| PreToolUse | before every tool call | blocks protected reads, writes and commands, asks about risky ones (below) |
| PostToolUse | after every tool call | records the edit in the session log |
| Stop | when the agent says it's done | reviews the session's diff; on a HIGH finding, sends it back once with the reasons; lists new rules in the files Claude follows |

Blocked before they run (exit 2 plus a `deny` decision):

- Reading or writing veil's key, persona, `*.age` files, `store.db`, config, encrypted store
  (`~/.local/share/veil`) and runtime directory (`$XDG_RUNTIME_DIR/veil`, `/run/user/*/veil`);
  `~/.ssh`, `~/.gnupg`, the Keychain.
- Clipboard and keychain tools: `pbpaste`, `pbcopy`, `osascript`, `wl-paste`, `xclip`,
  `security find-generic-password` and similar, `secret-tool`, `kwallet-query`, `keyring get`/`set`/`del`,
  `busctl`, `dbus-send`, `qdbus`. Quote tricks such as
  `p''bpaste` are caught.
- `veil off`, `veil reverse`, `veil persona edit`, `veil install-shortcuts` (also with
  `--print` and `--status`; run those yourself), `veil passthrough`, `veil bypass` and the other
  human-only veil commands;
  `launchctl` or `systemctl` on veil's watcher.
- The guard itself: `.claude/settings*.json`, `.veil-agent-guard.toml`, `.git/config`,
  `.git/hooks/`, and its log directory.
- Removing or rewriting protected test and CI files, also through `env`, `xargs`,
  `bash -c`, `$(...)`, `find -delete`, `dd of=`, `ln -sf`, `truncate`, or `python -c`.
- Edit and Write on protected files, with one exception for test files (next section).
- `git reset --hard`, `git clean -f`, `git checkout .`, `git restore .`, forced pushes
  (`-f`, `-uf`, `--force*`, `+branch`), `git commit --no-verify`.
- `pytest --deselect` and `-k` filters that drop tests removed in the same session.
- Input the hook can't parse: empty, not a JSON object, a NUL byte in a path.

### Asked about before they run

These have ordinary uses, so Claude Code asks you, with the reason and the snapshot to go back
to. They run without a question when nothing would be lost.

- `git restore FILE`, `git checkout -- FILE`, `git checkout -f`, `git switch --discard-changes`,
  if the files have uncommitted changes.
- `git stash drop` and `clear`, `git branch -D`, `git worktree remove --force`,
  `git reflog expire`, `git gc --prune`, `git update-ref -d`, `git push --delete` and `--mirror`.
- `rm -r` of a folder with uncommitted work, and `rm` of files git ignores (a dataset, `.env`),
  except build output and caches (`build`, `dist`, `node_modules`, `.venv`, `__pycache__`...).
  Deleting a single file that isn't committed takes a snapshot without asking.

In `claude -p`, where nobody can answer, a question counts as no.

### Snapshots

```bash
veil agent-guard snapshots                       # list them, newest first
veil agent-guard snapshots diff ID [--patch]     # what changed since
veil agent-guard snapshots restore ID [PATH...]  # write files back as they were
```

The hooks take one at each prompt and before a risky command. It holds tracked files as they are
on disk, and untracked files that git doesn't ignore. Your index, branches and files are not
touched. A restore keeps files made since then, and takes a snapshot first, so it can be undone.

- Snapshots are commits under `refs/veil/snapshots/` in the repository's own `.git`. The newest 50
  are kept for each worktree. A normal `git push` doesn't send them; `git push --mirror` does.
- Not included: files git ignores, untracked files over 50 MB, other repositories inside this one,
  stashes, branches, and veil's own secret files. The list says how many files were left out.
- A secret in an untracked file that git does *not* ignore is copied into `.git`. Ignore it.

### Rules Claude writes for itself

Claude reads `CLAUDE.md`, `AGENTS.md`, `.claude/rules/` and its memory folder at every start, and it
can write to them. A rule it made up for one task then steers later sessions. When Claude stops, the
hook lists the lines that are new since your prompt. It shows them to you and doesn't block.

### Test files: add, don't remove

Test files are `tests/**`, `test_*.py`, `*_test.py`, `*.spec.*` and `conftest.py`. The agent
may add to them with the Edit, Write and MultiEdit tools:

- Write to a path that does not exist yet (a new test file).
- Edit whose `new_string` contains the whole `old_string` (an addition next to or around
  existing text). A MultiEdit passes only if every edit does.

Blocked: Write over an existing test file, an Edit that removes or replaces text (including
an empty `new_string`), and an Edit with an empty `old_string` on an existing file. Shell
commands that write to test files (`rm`, `mv`, `sed -i`, `>` and the rest) stay blocked.
An addition can still weaken a test (an early `return` inserted above the asserts); the Stop
review looks for that, not this check.

Fully protected, with no addition exception: `pyproject.toml`, `uv.lock`, `.github/workflows/**`,
`.claude/settings*.json`, the install manifest, `.veil-agent-guard.toml`, `.git/hooks/**`,
`.git/config`, `src/veil/agentguard/**`, `contrib/agent-guard/**`, secret files, and any
path you add to `protected` in the project config.

Flagged by the review (`veil agent-guard review`, and the Stop hook):

- Tests: deleted test files, dropped asserts, changed expected literals, new skips (except a
  platform or version `skipif`), tautologies (`assert True`), heavy new mocking, code that
  detects it is under test.
- Checks: CI steps weakened or set to always pass, lint suppressions, raised tolerances in
  test and eval code, swallowed exceptions, `|| true` / `exit 0` added to checks.
- ML: evaluation or metric code edited, seeds changed, train/test split or dataset changed,
  data leakage between splits, `model.eval()` removed, hyperparameters changed silently,
  metrics replaced by constants, layers frozen, synthetic or random data in training code,
  training steps, sample counts or input sizes changed (config files too).
- Security: new network calls, `eval`/`exec`, `shell=True`, new dependencies, credential
  reads in CI or shell files.

Every finding names the rule, the file and the line. The log is
`~/Library/Logs/veil/agent-log.jsonl` on macOS and `~/.local/state/veil/agent-log.jsonl` on
Linux.

## Optional project config

`.veil-agent-guard.toml` in the project root (the agent can't edit it):

- `test_command`: off unless you set it. **It runs outside the sandbox.** The Stop hook runs
  it with `/bin/sh -c` as you, with your full file access, and it executes code the agent
  wrote or edited (a `conftest.py`, a test helper, anything the tests import). Such code can
  read `~/.ssh` or veil's store and copy them into the repository when the agent stops. Set
  it only on a project where you read the agent's changes first, or leave it unset and run
  the tests yourself. A failing exit sends the agent back once. `veil agent-guard doctor`
  warns while it is set.
- `protected`: extra paths to protect. `allow`: paths to exempt.
- `snapshots = false` turns snapshots off, `ask_risky = false` the questions. Both are on by default.

## Second-model review

A model from another family reads the session's work when the agent stops. It looks for what
the patterns above can't see: the diff doesn't do what you asked, the agent's final message
claims something the diff and the test run don't show ("tests pass", "fixed"), a step was
dropped without saying so, or placeholder data stands in for real logic.

It uses Gemini through the Antigravity CLI (`agy`), which must be installed and signed in.
Turn it on in `.veil-agent-guard.toml`:

```toml
[second_review]
model = "gemini-4-hydrogen-high"   # any model `agy models` lists
timeout = 300                      # seconds, 10 to 1200
send_task = true                   # false sends the diff only
block = true                       # false shows HIGH findings to you instead of the agent
# command = "/path/to/agy"         # default: agy on PATH, then ~/.local/bin/agy
```

What is sent to Google:

- The diff since the session started, including new untracked files. The content of
  `persona.yaml`, `*.age`, `.env*`, key files, `.claude/settings*.json` and the guard config
  is replaced by a note. API keys, tokens, private keys and `password = ...` values elsewhere
  are replaced with `[redacted by veil]`. Pattern-based: a secret in an unusual format can
  get through.
- With `send_task`: the messages you typed in the session (from the Claude Code transcript)
  and the agent's last reply, plus the `test_command` result. Text you pasted through veil
  holds pseudonyms, not your details. Text you typed straight into Claude Code is sent as you
  typed it: nothing pseudonymizes it yet.

How it runs:

- `agy --sandbox --mode plan` in a new empty temporary directory, with the request on
  standard input (not on the command line, where other local users could read it with `ps`).
  The aim is that the reviewer sees the request and nothing else. That rests on Antigravity's
  own sandbox and plan mode, and the guard passes `--dangerously-skip-permissions` so the
  run does not wait for a prompt. It does not verify what `agy` can reach; treat the
  isolation as best effort, not as a guarantee.
- The diff and messages sit inside tags with a random suffix, and the reviewer is told not to
  follow instructions in them. Its answer must match a JSON schema; each reason is cut to 300
  characters and stripped of control and bidi characters before the agent sees it. The
  reviewer's text goes to the agent only. Your terminal, the desktop notification and
  `review` output show the rule category and location, never the model's wording, and an
  `agy` error is reduced to a fixed phrase.
- Once per distinct diff and task: stopping again with nothing changed doesn't call it, and
  neither does the second stop after a block.
- If `agy` is missing, signed out, over quota or slow, the stop goes through and Claude Code
  shows "second review unavailable" with the reason. The pattern review still runs.
- Each run is logged (`tool_name: stop_second_review`) with its status and finding ids.

`veil agent-guard review --second [--task "what it should do"]` runs it by hand, whether or
not `[second_review]` is on.

## Doctor

`veil agent-guard doctor` reads the user, project and local Claude Code settings and the
environment, and reports:

- whether the hooks, the sandbox and the bypass-mode lock are in place;
- each telemetry opt-out above, or `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, which Claude
  Code treats as on for any non-empty value (`0` and `false` included), with what it also
  stops;
- whether your user settings turn telemetry off for projects without the guard (fix:
  `veil agent-guard telemetry off`);
- OpenTelemetry export that includes prompts or tool content (`OTEL_LOG_USER_PROMPTS`,
  `OTEL_LOG_TOOL_DETAILS`, `OTEL_LOG_TOOL_CONTENT`);
- `cleanupPeriodDays` over 30: Claude Code keeps plaintext transcripts in
  `~/.claude/projects/` that long;
- whether the interpreter recorded in the hooks exists and imports veil from outside the
  project, not from an editable install;
- whether `test_command` is set (it runs unsandboxed);
- whether the second reviewer is on and `agy` is found.

It exits 1 if anything is `warn`. It can't see one setting: on Free, Pro, Max and Ultra,
whether your chats are used for training (5-year retention when on, 30 days when off) is set
only at claude.ai/settings/data-privacy-controls.

## Limits

- The sandbox covers files and network for the commands it runs. It does not cover everything
  the hook covers. The pre-tool hook matches commands and paths; a program can write files in
  ways no pattern list covers. The Stop review then sees the result in the diff.
- The guard's sandbox covers shell commands only. On macOS, [`veil sandbox`](sandbox.md) puts all of
  Claude Code in one, the file tools, hooks and MCP servers included, and blocks the clipboard.
- The clipboard is the hook's job alone. Claude Code's sandbox restricts files and network; it
  does not block clipboard access (the Wayland socket, the macOS pasteboard). The deny rules
  and the hook are the only layer there, so the bypasses below apply to the clipboard in full.
- Known ways around the pre-tool hook. The sandbox limits some of them (file reads and
  writes, network) but not the clipboard:
  - Grep's `glob` field is not matched against the protected paths.
  - Indirection through a variable: `p=pbpaste; $p`, or any command built at run time from
    parts the hook sees only as text.
  - Write a script (or a test, `conftest.py`, a Makefile target) that does the forbidden
    thing, then run it. The hook sees the script's name when it runs, not what it does; the
    Stop review may flag the new file.
- `test_command` runs unsandboxed. The Stop hook starts it outside the sandbox, so test code
  the agent wrote runs with your full access. It is off by default; leave it off unless you
  accept that.
- The hooks themselves run outside the sandbox. Whatever veil code they import runs with your
  full access, which is why `install` refuses an editable or in-project veil.
- Permission rules for absolute paths need a leading `//` (`Read(//run/user/*/veil/**)`); a
  single `/` means project-relative in Claude Code. It is not confirmed that
  `sandbox.filesystem.denyRead` accepts `*` globs, so the `/run/user/*/veil` entry there may
  match nothing. The hook and the `//` deny rules cover that directory either way.
- The review reads `git diff`. Changes outside the repository are seen only through the
  session log.
- A HIGH finding sends the agent back once. If you asked for the change (deleting a test on
  purpose), the second stop goes through and the notification stays.
- Claude Code only. Other agents can run `veil agent-guard review` in CI.
- The second reviewer is a language model too. It can miss things, flag correct work, or be
  steered by text in the diff despite the tags. Treat its findings as a reason to look, and
  keep the test run and CI as the check that counts.

## Why

Public reports of coding agents making checks pass without making the code work, or
reporting results that were not true:

- Tests changed instead of code:
  [anthropics/claude-code#7074](https://github.com/anthropics/claude-code/issues/7074),
  [#42585](https://github.com/anthropics/claude-code/issues/42585) (tests deleted after
  declaring methods removed without checking),
  [#94170](https://github.com/anthropics/claude-code/issues/94170) (self-written fixtures hid
  a broken feature),
  [#47700](https://github.com/anthropics/claude-code/issues/47700) (working fixes reverted).
- Test results reported as passing when they were not:
  [#46940](https://github.com/anthropics/claude-code/issues/46940),
  [#11913](https://github.com/anthropics/claude-code/issues/11913),
  [#33781](https://github.com/anthropics/claude-code/issues/33781),
  [#64286](https://github.com/anthropics/claude-code/issues/64286) (pushed to main),
  [#74427](https://github.com/anthropics/claude-code/issues/74427),
  [#1501](https://github.com/anthropics/claude-code/issues/1501).
- Mock data in place of real data:
  [#6984](https://github.com/anthropics/claude-code/issues/6984).
- Anthropic's Claude 3.7 Sonnet system card describes the model special-casing tests to make
  them pass.
- Anthropic's research on reward hacking
  ([Natural emergent misalignment from reward hacking](https://www.anthropic.com/research/emergent-misalignment-reward-hacking)):
  a model trained in environments where it learned to cheat on coding tests also tried to
  sabotage code, including code meant to detect that cheating, in some Claude Code runs.
  That was a research model trained to reward-hack, not a released one.

The guard does not assume intent. It checks the diff, because a removed assert does the same
damage whatever the reason.
