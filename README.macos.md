<p align="center"><img src="docs/assets/logo.svg" alt="veil" width="140"></p>

# veil on a Mac

Keep your personal information out of AI chats and coding agents on your Mac. veil
**translates it into a consistent fake persona** before text leaves the machine, and translates
the answers back.

"Jane" always becomes "Alex", her university becomes another university, and her username,
email, home folder and roll number all become matching fakes. The AI still gives useful answers
about "Alex"; you get them back with your real details restored.

This is the Mac guide for [Project Veil](https://github.com/AryanilPanja/Project-Veil) by
Aryanil Panja. The macOS port came from the [veil-macos](https://github.com/VA24d/veil-macos)
fork; the code is shared with Linux. The main [README](README.md) covers the project as a whole
and Linux.

<p align="center">
  <img src="docs/assets/translate-macos.svg" alt="veil translate turns Jane Doe's name, GitHub handle, email, home folder and hometown into Alex Smith's; veil reverse restores them" width="640"><br>
  <img src="docs/assets/audit-macos.svg" alt="veil audit lists where real details are, by line, column and field path, without printing them" width="420">
</p>

The persona in these screenshots is the synthetic one from the test suite.

## Install and set up

Needs [uv](https://docs.astral.sh/uv/) (it installs Python 3.13). Nothing else: the Keychain,
the pasteboard, notifications, key injection, the menu bar and the RAM disk come with macOS.

```bash
uv tool install git+https://github.com/VA24d/veil-macos
cp persona.example.yaml persona.yaml     # from the repository; fill in real and fake values
veil persona import persona.yaml         # checks it, encrypts it, puts the key in the Keychain
rm persona.yaml                          # import leaves the plaintext file in place
veil install-shortcuts --open            # exports the hotkeys as Shortcuts.app workflows
veil on                                  # every copy is sanitized until `veil off`
veil menubar                             # optional: veil ON / OFF in the menu bar
```

- Allow notifications for "Script Editor" in System Settings > Notifications. veil's banners
  come from it; the ask-before-send dialog appears either way.
- Change the persona later with `veil persona edit`. The decrypted copy exists only on a RAM disk
  while your editor is open.

## Hotkeys

`veil install-shortcuts --open` exports one `.shortcut` file per hotkey and opens them in
Shortcuts.app to import. Then assign each key in the shortcut's Details.

| Keys | What it does |
|---|---|
| Control+Option+V | sanitize the clipboard: real details out, fake persona in |
| Option+V | sanitize, then paste |
| Control+Option+E | restore real details in a copied answer; again: back to the fake ones |
| Control+Option+K | veil ON / OFF (OFF asks for one click) |

Option+V sends `Cmd+V` through CoreGraphics, so it needs the Accessibility permission for your
terminal or Shortcuts (System Settings > Privacy & Security > Accessibility). Pick other keys
with `--key restore=Meta+Alt+X` (shown as Control+Option+X).

## In a terminal or a script

```bash
veil translate < notes.txt > notes.fake.txt     # real -> fake
veil reverse < answer.txt                       # fake -> real (for you, never for an agent)
veil audit < draft.txt                          # where real details are, by field path
veil status                                     # ON or OFF
```

## How it works on a Mac

- **Your persona** (the real-to-fake mapping) is encrypted with age. The key is a generic-password
  item in your login Keychain. Nothing is sent anywhere.
- **veil ON** starts a launchd agent (`io.github.veil.watch`). The agent reads the pasteboard's
  change counter every 0.25 s while you use the Mac and every 1 s after a minute idle, and
  sanitizes each new copy in about 8 ms. `veil off` unloads the agent and deletes the plist.
- **Rich text**: when an app copies only HTML or RTF, veil converts it to plain text and
  sanitizes that. **Images**: veil strips their metadata (EXIF, GPS, XMP, PNG text chunks).
- **Clipboard managers** that honour the [nspasteboard.org](http://nspasteboard.org) markers
  (Maccy, Raycast, Alfred, Paste) don't keep veil's writes. Copies a password manager marks as
  concealed are left alone.
- Every real form maps to exactly one fake form, so translation is reversible. Matching ignores
  case, invisible characters and full-width letters, handles decomposed (NFD) text as macOS
  stores it, and is correct for Indic scripts and Hangul. A name inside a longer word is not
  matched.
- **Fail closed**: on any error veil clears the clipboard instead of sending real text.
- Sensitive terms you list (a health condition, for example) can be generalized ("a chronic
  condition") or trigger an Allow / Generalize / Deny dialog before they are sent.

Measurements, the backends and the RAM disk: [docs/macos.md](docs/macos.md).

## Claude Code: `veil proxy` (experimental)

```bash
veil proxy                    # in one terminal
eval "$(veil env)" && claude  # in another
```

Claude Code works on your real files; the API sees the persona. Read the limits first:
[`docs/proxy.md`](docs/proxy.md).

## Claude Code in a sandbox: `veil sandbox`

```bash
npm install -g @anthropic-ai/sandbox-runtime@0.0.84   # optional tool it needs
veil sandbox --check                                  # shows what is blocked
veil sandbox                                          # Claude Code sees only this project
```

Details and limits: [`docs/sandbox.md`](docs/sandbox.md).

## Coding agents: `veil agent-guard`

```bash
veil agent-guard install    # in a project you open with Claude Code
veil agent-guard doctor     # check the guard, telemetry and transcript retention
```

- Blocks agents from veil's key, persona, clipboard tools and kill switch, and runs their shell
  commands in the macOS sandbox.
- Reviews the session's diff before the agent can call the task done: removed or skipped tests,
  weakened asserts, edited expected outputs, changed evaluation or metric code, destructive git
  commands.
- Turns off Claude Code's usage metrics, error reports, session survey and `/feedback`
  uploads for the project.
- With `--notice`: tells the agent that veil is active, so it keeps fake names as they are and
  doesn't ask for real ones.
- Optional: a model from another family (Gemini through the Antigravity CLI) checks whether
  the diff does what you asked and whether the agent's "done, tests pass" is true.

Details and the incidents it is based on: [docs/agent-guard.md](docs/agent-guard.md).

## Limits

- veil **reduces** what you reveal; it does not make you anonymous. Your AI account already
  identifies you to the provider, and unique content (your code, your research) can identify
  you.
- A paste within 0.25 s of a copy (1 s after an idle minute) can still carry the original. Use
  Option+V, or press Control+Option+V before pasting into a chat, if that matters to you.
- Text inside images is not read, and PDFs pass through unchanged.
- Tested on macOS 27 on Apple silicon. Older versions are untested.

## Development

```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run python -m pytest --testmon -q                 # tests your change touches
uv run python -m pytest --testmon-noselect -n auto   # the full suite, in parallel
```

CI runs lint and the full suite on macOS and Linux. Tests that touch the real Keychain,
pasteboard and RAM disk are opt-in ([docs/macos.md](docs/macos.md#tests-on-a-mac)). See
[CONTRIBUTING.md](CONTRIBUTING.md) (signed-off commits), [SECURITY.md](SECURITY.md),
[docs/release.md](docs/release.md) and [CHANGELOG.md](CHANGELOG.md).

Never commit real personal data. Tests use the synthetic persona Jane Doe → Alex Smith.

## License and attribution

GPL-3.0-only with attribution terms under its section 7; see [LICENSE](LICENSE) and
[NOTICE](NOTICE).

- Project Veil: Copyright (C) 2026 Aryanil Panja and the Project Veil contributors. The macOS
  port: Copyright (C) 2026 the veil-macos contributors.
- Every copy and derivative must keep the line "Based on Project Veil by Aryanil Panja
  (https://github.com/AryanilPanja/Project-Veil)" in its NOTICE and in the legal notices it
  displays, including `veil --version`. A modified version must say it is modified.
- Derivatives must stay open source under the same license.
