# Claude Code in a sandbox (macOS)

```bash
cd your-project
veil claude
```

This starts three things together. The [translating proxy](proxy.md) hides your real details in
what Claude Code sends. A sandbox limits what Claude Code can read, change and reach on your Mac.
Claude Code runs inside it. When you quit Claude Code, the proxy stops too.

The sandbox is there because Claude Code's own sandbox only covers the shell commands it runs. Its
file tools, hooks and MCP servers run outside it, with your full access.

## The first time

You need:

- your persona imported (`veil persona import`, see the [Mac guide](../README.macos.md#install-and-set-up));
- Claude Code;
- Node.js 22.12 or later, with `npm`.

veil then asks two things:

1. To install the sandbox. This is Anthropic's
   [sandbox-runtime](https://github.com/anthropics/sandbox-runtime) (`srt`, a beta), version
   0.0.84, about 20 MB. `npm` puts it in veil's data directory. If you say no, nothing starts. If
   you already have that version as the `srt` command, veil uses it and doesn't ask.
2. To sign in to Claude. Say yes and your browser opens. This runs `claude setup-token`, which
   makes a token that lasts a year. You may have to paste the token it shows. veil keeps it
   encrypted and uses it for all your projects.

Both questions need a terminal. Run `veil claude` by hand once before you use it in a script.

## Everyday use

```bash
veil claude -- --resume            # Claude Code's own arguments go after --
veil claude --project ~/code/app   # another directory than this one
veil claude --check                # tries to get out, shows what was blocked, and stops
```

`--check` needs the persona and the sandbox, but no sign-in. It doesn't start Claude Code.

Three options open more. Each can be given several times.

- `--allow-host pypi.org` lets the sandbox reach one more host. `*.example.com` covers its
  subdomains.
- `--read PATH` opens one more file or directory for reading, for example a toolchain in your home
  directory (`--read ~/.nvm`).
- `--write PATH` opens it for reading and writing.

A fourth, `--allow-repos`, lets commands create git repositories in the sandbox's temporary
directory. Test suites that run `git init` need it. See [git](#git) for the risk.

Your home directory itself, `~/.ssh`, the Keychain, sign-ins and veil's own files can't be opened.

## Signing in

```bash
veil claude --sign-in     # sign in, or replace the saved sign-in
veil claude --sign-out    # delete the saved sign-in
```

The token stays outside the sandbox. Claude Code gets a placeholder, and the proxy puts the real
token on each request. `--sign-out` deletes veil's copy only. The token itself stays valid for up
to a year; you can revoke it in your account settings on claude.ai.

Without a saved sign-in, veil uses `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` from your shell
in the same way.

If you have neither and say no to the question, Claude Code asks you to sign in inside the
sandbox. That sign-in is for this project only, and commands in the sandbox can read it. veil asks
its question again at the next start.

## The log

The proxy writes to `proxy.log` in `~/.local/state/veil-sandbox/<a code for the project>/`, not
to your screen. To find the latest one:

```bash
ls -t ~/.local/state/veil-sandbox/*/proxy.log | head -1
```

It holds routes, status codes and counts, never your text. veil empties it at a start if it has
grown past 1 MB.

## What Claude Code can reach

| | Inside the sandbox |
|---|---|
| The project | read and write |
| The project's `.git` | commits work, in a linked worktree too; `hooks`, `config` and the like can't be changed ([more](#git)) |
| Files that make programs outside run something: `.claude` settings, hooks, skills, plugins, commands and agents, `.mcp.json`, `.vscode`, `.idea`, `.cursor`, `.husky` | can't be created or changed, at any depth. Links in them at the top of the project: what they lead to can't be changed either |
| The rest of your home directory, other disks, temporary files of other programs | can't be read, apart from what Claude Code needs to run (the programs, your git settings) |
| Login Keychain, clipboard, other apps, list of running programs, their arguments and environment variables | blocked |
| Terminals | only the one veil makes for this session. Sequences that set the clipboard or save a file are taken out of the output |
| Network, with a sign-in that veil holds | only veil's proxy, plus each `--allow-host` |
| Network, signed in inside the sandbox | the proxy, `claude.ai`, `platform.claude.com`, plus each `--allow-host` |
| Environment variables | a short list; `GITHUB_TOKEN`, `AWS_…` and the like stay outside |
| Claude Code's telemetry | switched off |

Each project gets its own Claude Code settings in `~/.local/state/veil-sandbox`. Conversations of
other projects, your user settings, plugins and skills are not visible.

## What the API may do for a command inside

The API itself can fetch things, which would be a way around the host list. `veil claude` refuses
requests that ask for it: images and documents given as a URL, MCP servers that the API connects to,
and API tools such as `web_fetch` and code execution. Apart from messages, the proxy passes on only
the list of models, so other data of your account stays closed.

Web search stays on. A search query leaves your Mac and goes on to a search engine.

MCP servers that Claude Code starts itself run in the sandbox like everything else.

## Git

git runs commands that it finds in a repository's settings. A command in the sandbox could leave
such a setting behind, and your next `git status` outside would run it. So in the sandbox:

- `git config`, `git remote add`, `git worktree add`, `git submodule` and changes to hooks fail.
  Do these outside.
- Files that your git settings include (`include.path`), and a hooks directory set with
  `core.hooksPath`, can't be changed.
- No new repository can be created, in the project or in the temporary directory. `git init` and
  `git clone` fail. `--allow-repos` opens the temporary directory for them. Don't run git yourself in
  `~/.local/state/veil-sandbox` after that.
- Repositories further down in the project, submodules included, can be read but not committed to.
  Start `veil claude` in the submodule to work on it.
- `git push` over SSH doesn't work, because your keys stay closed.

Three things need your attention outside:

- Finish or abort a rebase in the sandbox if you started it there. The list of steps lies in `.git`
  and can hold commands.
- Programs in the project that git starts are ordinary files, and Claude Code can edit them. Examples
  are `.pre-commit-config.yaml`, a filter or an `fsmonitor` script. Look at them before you commit.
- git also accepts a directory without `.git` as a repository if it has the right files in it.
  `git config --global safe.bareRepository explicit` switches that off.

## The sandbox alone: `veil sandbox`

`veil sandbox` runs Claude Code in the same sandbox and starts no proxy. **Your real details are
sent to the API.** It takes the same `--project`, `--allow-host`, `--read`, `--write`, `--check`
and `--` arguments.

```bash
cd your-project
veil sandbox
```

The differences from `veil claude`:

- It reaches `api.anthropic.com`. It also reaches `claude.ai` and `platform.claude.com`, unless
  your shell has `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`.
- It doesn't use the sign-in saved by veil. You sign in inside, once per project, or set one of
  those two variables. Either way, commands in the sandbox can read it.
- If your shell points at a running `veil proxy` (`eval "$(veil env)"`), the API host is taken off
  the list and the proxy is the only way to the API. If that proxy isn't running, nothing starts.

## Limits

- **Look at the changes before you run the project outside.** Claude Code can edit your `Makefile`,
  `package.json`, tests and build scripts. That is its job, and no sandbox can tell a good edit from
  a bad one. Run outside, they have your full access.
- Images and PDFs are sent as they are. veil doesn't look for your details in them.
- **Every allowed host is a way out.** A command in the sandbox can send the project to any host it
  can reach. Keep the list short. `github.com` is a wide opening.
- With `veil claude`, a command in the sandbox can't read your saved sign-in. It can still send
  requests through the proxy while the session runs. They are billed to your account, and a hostile
  command could put encoded text in them, which veil doesn't recognize.
- All projects share one saved sign-in.
- The sandbox shares the Mac's kernel. For code you don't trust at all, use a virtual machine, such
  as [Docker Sandboxes](agent-guard.md#optional-docker-sandboxes-sbx).
- Hardware details (model, serial number, hardware ID) and the names of installed apps stay
  readable.
- Tools inside that need to create terminals of their own, such as `script` or `tmux`, don't work.
- macOS's `mktemp` ignores `TMPDIR` and fails when called without a path.
  `mktemp "$TMPDIR/x.XXXXXX"` works.
- Programs that start their own macOS sandbox fail inside this one (`swift build` does; it has
  `--disable-sandbox`). Claude Code's own sandbox is switched off in here for the same reason.
- Pasting an image into Claude Code doesn't work, because the clipboard is blocked.
- veil's guard works inside, if `veil` was installed as a tool (`uv tool install`).
- No `.claude` directory can be created, moved or deleted inside, in subdirectories too. Make it
  outside first if you want Claude Code to write notes or rules there.
- The short name of a running program can be read by someone who guesses its process number.
- Copying from inside Claude Code to your clipboard doesn't work. Select the text with the mouse.
- Directories with `*`, `?`, `[` or `]` in their names can't be used.
- macOS only.

## What has been tested

Checked by hand with Claude Code 2.1.358 against a fake API: script mode, resuming a session, the
interactive screen, resizing the window, and all 18 checks of `--check`.
Two security reviews found ways out. Those through files, terminals and other programs were tried
again in the real sandbox after the fixes, and all were blocked. The refused API requests are covered by unit tests.

Not tested: `veil claude --sign-in` with a real account, and `veil claude` against the real API.
