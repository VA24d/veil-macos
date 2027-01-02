# Changelog

Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions: SemVer.

## Unreleased (veil-macos)

Changes in the veil-macos fork of Project Veil by Aryanil Panja.

### Fixed

- `veil sandbox` (macOS): a command in the sandbox could write to your other terminal windows and
  read what you typed there. Claude Code now gets a terminal of its own, and the sandbox opens
  only that one. Tools inside that need to create terminals, such as `script` or tmux, don't work.
- `veil sandbox`: a command could leave something behind that runs outside later: git settings in
  `.git`, in a submodule or in a new repository, files in `.claude/skills`, `.husky` or `.vscode`, or
  a program in `node_modules/.bin` that veil itself would start. All of these are closed now.
  `git init` needs `--allow-repos` and works in the temporary directory only.
- `veil sandbox`: a command could read the environment variables of your other programs, API keys
  included. This is closed now.
- `veil sandbox`: output could set your clipboard through the terminal (OSC 52). Such sequences are
  taken out.
- Proxy: a request target with `%`, `.` or `..` in its path is refused. With an old Starlette it could
  reach another route than the one that was checked.
- `veil sandbox`: with its output piped, a command could read what you type in the terminal. Input
  from a terminal is now empty in that case.
- `veil sandbox`: files created inside it had mode 0600. They now get your usual umask.
- Proxy: several proxies can now use the history at the same time.
- Proxy: Claude Code's auto mode works when a folder or branch name holds one of your details. The
  description of the session that auto mode sends (`safeguards`) is translated; before, the proxy
  refused every such request.
- Proxy: an MCP tool whose name holds a persona detail no longer makes every request fail (#24).
  The name is translated in `tools`, `tool_choice`, earlier tool calls, tool references and text,
  and the model's calls are mapped back to the real name, streamed or not. A name that would
  clash with another tool, or exceed 64 characters, is cut and numbered.
- Proxy: a streamed answer could keep part of a fake name when it ran into the start of a
  `never_reverse` phrase (`SmithAlex Smith Stadiumx`). It now equals the answer restored in one piece.
- Proxy: a forked session (`--fork-session`) now reads its parent's encrypted record, so earlier
  turns are sent as they were instead of being translated again (#24). The parent is found by the
  thinking signatures and tool call ids the fork repeats, which only one conversation can have.
- A name with `contexts` at the edge of its context window was translated on the way out and not
  restored, so the fake stayed in the answer (#83). Every guarded name now counts one unit of
  distance in its real and its fake spelling, translated or not, so both directions measure the
  same. Because distances only get shorter, some names just outside a window before are now
  translated; none that were translated before are left. A guarded name that is part of another
  name, or holds part of one, can still leave a fake in the answer at the edge of a window.
- `veil persona check` now takes `fold` into account (#79). A fake that holds a real name only
  once look-alikes or accents are folded away (`Jane` with `fold: [accents]`, and a fake
  `Jané Holt`) is reported as E014 (E012 when the whole fake folds onto it), because the engine
  would read that fake as the real name when the output is sanitized again and restore the wrong
  person. The same check runs over the generated name joins. The engine refuses to start on such
  a persona, like any other bijection error. Personas without `fold` are checked as before.
- The original is now also removed from KDE Klipper's history after a Deny (ask-before-send)
  and after an error that clears the clipboard, not only after a successful sanitize (#39).
  The history is rebuilt the same way, ending on a veil placeholder and a clear, so Klipper's
  "prevent empty clipboard" cannot put the original back. Watcher runs still leave the history
  alone. Messages report the result, value-free.
- macOS: a clipboard owner that never hands over its data no longer stalls the copy watcher.
  Reads are given 2 s; after that veil clears the clipboard and notifies, the restore key
  included (the notification says if it could not clear it). Copies from other apps are still
  read, until 3 reads are stuck at once.
- macOS: a copy made while veil waits on a hung owner is now read instead of cleared unread
  (at most 3 reads, about 6 s at the longest; a copy still unread after that is cleared). At the
  cap of 3 stuck reads, password-marked copies, copied files and veil's own write (a hotkey
  run's result) are no longer cleared: the types are checked first and ask no app for data.
  `docs/macos.md` now says so (#78).

### Added

- `veil claude` (macOS): one command that starts the proxy, the sandbox and Claude Code. With a
  sign-in (`--sign-in`, kept encrypted for all projects, or `ANTHROPIC_API_KEY` or
  `CLAUDE_CODE_OAUTH_TOKEN` from the shell), the token stays outside the sandbox and the proxy is
  the only address Claude Code can reach, apart from `--allow-host`. See `docs/sandbox.md`.
- `veil sandbox` (macOS): runs all of Claude Code in one sandbox that can read and change only the
  project and reach only the hosts it needs; behind `veil proxy`, the proxy is the only way to the
  API. `veil sandbox --check` tries to get out and shows what was blocked. See `docs/sandbox.md`.
- The sandbox uses veil's own rules for the one built into macOS. Anthropic's sandbox-runtime, Node.js
  and `npm` are no longer needed. Only the project, system programs and developer tools can be read;
  anything else on the Mac looks as if it didn't exist. veil tests the sandbox before each start, and
  in full after a macOS update.
- `veil agent-guard install`: Claude Code refuses to start when its sandbox can't
  (`failIfUnavailable`), and sandboxed commands can't read the sign-ins of AWS, Azure, Google Cloud,
  Kubernetes, Docker, npm and git. Run `install` again to get this.
- Proxy off levels (#25). `veil passthrough`: a separate proxy that forwards your real details
  unchanged, on port 8788 with its own token, after a typed confirmation, optionally for a limited
  time (`--for`).
- `veil bypass`: a typed confirmation, then a new Claude Code conversation without the proxy. It
  takes no Claude Code options, so a translated conversation can't be resumed through it.
- The proxy refuses any request with an `x-veil` header. `veil on`/`off` don't change it.
- A critical notification when `veil proxy` dies.
- `veil status` has a second line for the proxy.
- agent-guard denies `veil passthrough` and `veil bypass`.
- `veil persona check` warning W116: a fake that is a common word (`AS`, `Will`, `Max`). Restoring a
  reply would change that word everywhere, in code too.
- `veil proxy` and `veil env` (experimental): a local proxy that hides your details in what Claude
  Code sends and puts them back in what it receives (#22). See `docs/proxy.md`.
- `veil persona check` warning W115: two real names that become equal once one of them is
  folded (`Jane` with accents folded, and someone called `Jáne`) (#79). GETTING-STARTED now
  lists what `fold` does not cover.
- `veil agent-guard`: snapshots of the working tree at each prompt and before a risky command
  (`veil agent-guard snapshots [diff|restore]`); a question before commands that can throw work away;
  a note when the rules Claude follows changed during a session; review rules for frozen layers,
  replaced training data and changed training length. Run `veil agent-guard install` again to add
  the new hook.
- Opt-in matching of look-alike letters and accents in names (#37): `fold: [confusables, accents]`
  on a name field. Off by default. The reply restores the plain name, not the spoofed spelling.
- Names split by a hyphenated line break (`Jane Do-` / `e`) are now matched (#35). The break is
  joined only between lowercase Latin letters; the fake is written on one line, so a round trip
  returns the name without the break. Spaces of any width may indent the second line, and
  invisible characters around the break are ignored. A break between two complete names
  (`jane-` / `doe`) is not joined: each name is replaced and the line break stays.
- macOS support (`docs/macos.md`):
  - age key in the login Keychain (Security.framework through ctypes);
  - clipboard through NSPasteboard, with the nspasteboard.org marker types;
  - a resident copy watcher run by launchd that polls the pasteboard change counter
    (0.25 s while you use the machine, 1 s when idle);
  - notifications, the ask-before-send dialog and the OFF confirmation through `osascript`;
  - plaintext for `veil persona edit` on a verified `ram://` RAM disk;
  - debugger attach denied with `ptrace(PT_DENY_ATTACH)`;
  - `.shortcut` workflow export for Shortcuts.app (`veil install-shortcuts --open`; `--sign` is opt-in and contacts Apple's signing servers);
  - sanitize-then-paste (`veil clip paste`) via CoreGraphics `CGEventPost` (`Cmd+V`, with Accessibility check and modifier-release wait);
  - menu-bar status and quick-toggle accessory app (`veil menubar`) via AppKit `NSStatusBar` over ctypes.
- `veil audit --format json`: machine-readable value-free JSON findings (`line`, `column`, `path`, `kind`).
- `veil agent-guard`: Claude Code hooks that block coding agents from veil's key, persona,
  clipboard and kill switch, and review their diffs for removed or weakened tests, changed
  evaluation code and destructive git commands (`docs/agent-guard.md`).
- `veil agent-guard telemetry off | on | status`: Claude Code's telemetry opt-outs for every
  project (user settings) or one (`--project`), reversible, with a per-layer status.
  Auto-update is left on.
- `doctor` counts any non-empty `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` as on, as Claude
  Code does, and says what else it stops.
- docs/agent-guard.md: an optional recipe for running Claude Code in Docker Sandboxes with
  its telemetry hosts denied.
- Tracked Claude Code settings for the guard (`contrib/agent-guard/claude-settings.json`):
  deny rules plus the OS sandbox with no unsandboxed escape.
- agent-guard second-model review (`[second_review]` in `.veil-agent-guard.toml`, or
  `veil agent-guard review --second`): Gemini through the Antigravity CLI (`agy`) reads the
  session's diff, the user's requests and the agent's final message, and reports work not
  done, claims the diff doesn't support, silently dropped steps and fake data. A HIGH finding
  sends the agent back once. Secret files and secret-looking values are removed first.
- `veil agent-guard install` sets `DISABLE_TELEMETRY`, `DISABLE_ERROR_REPORTING`,
  `CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY` and `DISABLE_FEEDBACK_COMMAND` for the project.
- `veil agent-guard doctor`: checks the hooks (including interpreter path existence and
  `CLAUDE.md`/`AGENTS.md` notice blocks), sandbox, telemetry opt-outs, OpenTelemetry
  prompt export, transcript retention (`cleanupPeriodDays`) and the second reviewer.
- agent-guard hardening after review: hooks run as `python -I -m veil agent-guard hook ...`
  (isolated mode); `doctor` warns about an editable or in-project veil and about a set
  `test_command`, which runs unsandboxed; Linux secret locations (`~/.local/share/veil`,
  `$XDG_RUNTIME_DIR/veil`, `/run/user/*/veil`, `store.db`), keyring and D-Bus tools and
  `veil install-shortcuts` are blocked; the Edit and Write tools may add to test files but not
  remove from them; `install` keeps a `.bak`, records what it added so `uninstall` removes
  exactly that, and writes `CLAUDE.md`/`AGENTS.md` only with `--notice`; the second-model
  request goes to `agy` on stdin and model text is kept out of notifications and terminal
  output; high findings exit with `FINDINGS` (1).
- agent-guard second review round: `install` refuses a veil that is an editable install or
  imported from inside the project (exit 2) unless `--allow-editable` is passed, and `doctor`
  checks the interpreter recorded in the hooks; absolute `/run/user` permission rules use the
  `//` form; only `keyring get`, `keyring set` and `keyring del` are blocked, so
  `grep keyring src/` runs; the docs say the sandbox does not cover the clipboard.
- `SECURITY.md`, `CONTRIBUTING.md`, `docs/release.md`.
- An ASCII banner for interactive `veil` and `veil --help`.
- PNG and JPEG images on the clipboard lose their metadata (EXIF, GPS, XMP, PNG text chunks,
  data after the image end, JFIF thumbnails); TIFF, HEIC, GIF, WebP and BMP on macOS are
  converted to PNG first, with EXIF orientation baked into the pixels. When other formats are offered beside the image, only the cleaned
  image is written back. On Linux a GIF, WebP or BMP offered alone is left unchanged.
- Images over 100 megapixels (or 32768 pixels on a side) are refused before ImageIO decodes them
  on macOS. A PNG with an unknown critical chunk is refused. An RTF numeric parameter longer
  than 10 characters is refused.
- Copies offered only as HTML or RTF are converted to plain text and sanitized. Soft hyphens
  and zero-width characters are removed during the conversion.

### Changed

- License: GPL-3.0-only, with the upstream author's permission. `NOTICE` and
  `veil --version` carry the attribution required under section 7(b).
- `secretstorage` and `jeepney` install on Linux only.
- `veil audit` also reports listed sensitive terms (by position and category).
- `veil --help` names the macOS hotkeys (Control+Option) and Shortcuts.app on macOS.
- macOS resident copy watcher (`clip/watch.py`) calls `sanitize_auto` directly without re-parsing CLI arguments or re-running `hardening.apply()` on every clipboard copy.
- `PasteboardClipboard.write_text` sets `org.nspasteboard.AutoGeneratedType` alongside `TransientType` and `ConcealedType`.
- `NOTICE` merges the upstream wording (contributors, Appropriate Legal Notices) with the port's
  copyright and the section 7(c) term.

### Fixed

- `veil translate` sent ASK and GENERALIZE sensitive terms unchanged; it now generalizes them,
  as the clipboard path already did.
- NFD Hangul (what macOS produces) was neither translated nor audited.
- A name hidden with two joiners in a row ("Ja" + ZWJ + ZWJ + "ne") was not matched.
- A combining mark before an uppercase name ("q" + U+0301 + "JD") hid the case boundary.
- One ligature in a large text multiplied matcher memory (200 KB of text: 58 MB, now 8.6 MB).
- The digit and ORCID generators crashed on superscript digits and on a labelled ORCID.
- Generated and derived forms could collide with other entities' forms, which failed only
  later, at lexicon build.
- Academic year context was built from forms that are not translated, so a fake year could
  leak into restored text, or a real one be reversed.
- `veil persona check` accepted flow-style YAML that the canary step then rejected after the
  edit session.
- Reading a FIFO or `/dev/zero` as input read without a limit.
- argparse errors echoed the value of `--version=<value>`.
- Test ids are deterministic, so `pytest -n auto` works.
- macOS watcher: a copy made while a sanitize ran could be absorbed and left unsanitized; the
  change count is now taken before the sanitize.
- macOS: `runtime_dir()` ran `mount` and `hdiutil info` on every call; the verified RAM disk is
  now cached per process and re-checked by device and inode. With `XDG_RUNTIME_DIR` set, a
  missing `/proc/self/mountinfo` falls back to the RAM disk instead of raising.
- macOS: `veil status` could say ON for a launchd agent that was loaded but crash-looping; the
  agent counts as running only with `state = running`, and `veil status` warns when veil is ON
  but the agent is not running.
- macOS: `veil install-shortcuts` no longer signs by default and no longer prints the data
  folder path; `--sign` is the opt-in that contacts Apple's signing servers. Tests can no longer
  reach the real `/usr/bin/shortcuts`.
- macOS: text offered only as `public.utf16-plain-text` was left unsanitized; it is now read
  and sanitized.
- macOS menu bar: each refresh drains an autorelease pool, and errors go through
  `ui.report_error`.
- CI: the macOS job runs the dependency audit; `pytest-timeout` is dropped; `uv.lock` is
  regenerated with uv 0.12.24.
