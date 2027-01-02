# A sandbox for Claude Code (macOS)

Claude Code's own sandbox covers the shell commands it runs. Its file tools, hooks and MCP servers run
outside it, with your full access. `veil sandbox` puts all of Claude Code inside one sandbox.

veil writes the rules. Anthropic's [sandbox-runtime](https://github.com/anthropics/sandbox-runtime)
(`srt`, a beta) enforces them with the sandbox built into macOS. There is no virtual machine and no
Docker. `srt` is optional, and veil doesn't install it:

```bash
npm install -g @anthropic-ai/sandbox-runtime@0.0.84   # the version veil was tested with

cd your-project
veil sandbox --check      # tries to get out and shows what was blocked
veil sandbox              # starts Claude Code
veil sandbox -- --resume  # arguments for Claude Code go after --
```

Together with the [proxy](proxy.md), your details are hidden as well:

```bash
veil proxy                # in one terminal
eval "$(veil env)"        # in another one
veil sandbox
```

`veil sandbox` notices that the shell points at the proxy. The API host is then taken off the list of
allowed hosts, so the proxy is the only way to reach the API. If the proxy isn't running, nothing starts.

## What Claude Code can reach

| | Inside the sandbox |
|---|---|
| The project | read and write |
| The project's `.git` | commits work, in a linked worktree too; `hooks` and `config` can't be changed |
| The project's `.claude/settings*.json`, `.claude/hooks`, `.mcp.json` | can't be changed |
| The rest of your home directory, other disks, temporary files of other programs | can't be read |
| Login Keychain, clipboard, other apps, list of running programs | blocked |
| Network | `api.anthropic.com`, `claude.ai`, `platform.claude.com`; anything else needs `--allow-host` |
| Environment variables | a short list; `GITHUB_TOKEN`, `AWS_…` and the like stay outside |
| Claude Code's telemetry | switched off |

Options:

- `--allow-host pypi.org` lets commands reach one more host. `*.example.com` covers its subdomains.
- `--read PATH` and `--write PATH` open one more file or directory, for example a toolchain in your
  home directory (`--read ~/.nvm`). Your home directory itself, `~/.ssh`, the Keychain, sign-ins
  and veil's own files can't be opened.

## Signing in

Each project gets its own Claude Code settings in `~/.local/state/veil-sandbox`. Conversations of other
projects, your user settings, plugins and skills are not visible. It also means you sign in once per
project: Claude Code shows a link, and you paste the code it gives you. To skip that, run
`claude setup-token` once outside and set `CLAUDE_CODE_OAUTH_TOKEN` in the shell.

## Limits

- **Every allowed host is a way out.** A command in the sandbox can send the project to any host on the
  list, the API included. Keep the list short. `github.com` is a wide opening.
- The sign-in is readable inside the sandbox, because Claude Code runs there.
- The sandbox shares the Mac's kernel. For code you don't trust at all, use a virtual machine, such as
  [Docker Sandboxes](agent-guard.md#optional-docker-sandboxes-sbx).
- Hardware details (model, serial number, hardware ID) and the names of installed apps stay readable.
- The interactive screen needs access to terminals. A command in the sandbox could therefore write to
  another terminal window of yours, or read what you type there. Claude Code with `-p` has it too.
- macOS's `mktemp` ignores `TMPDIR` and fails when called without a path. `mktemp "$TMPDIR/x.XXXXXX"` works.
- Programs that start their own macOS sandbox fail inside this one (`swift build` does; it has
  `--disable-sandbox`). Claude Code's own sandbox is switched off in here for the same reason.
- Pasting an image into Claude Code doesn't work, because the clipboard is blocked.
- veil's guard works inside, if `veil` was installed as a tool (`uv tool install`).
- macOS only. Tested on macOS 27 with Claude Code 2.1.358 against a fake API: files, shell commands,
  commits, resuming a session and the interactive screen. Signing in hasn't been tested yet.
