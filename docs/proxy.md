# The Claude Code proxy (experimental)

The proxy runs on your machine between Claude Code and the Anthropic API. Your real details are
replaced in everything Claude Code sends (prompts, file contents, tool output) and put back in what
it receives, so it edits your real files while the API sees the persona.

## The easy way

```bash
cd your-project
veil claude
```

This starts the proxy and Claude Code together, with Claude Code in a sandbox (macOS only). See
[the sandbox page](sandbox.md). Each `veil claude` has its own proxy, on a port the system picks,
and it stops when Claude Code does.

## In two terminals

For other setups, such as Linux or Claude Code without the sandbox:

```bash
veil proxy          # in one terminal; Control+C stops it
eval "$(veil env)"  # in another one
claude
```

`veil env` sets `ANTHROPIC_BASE_URL` and a header with a local token for that terminal only. Other
terminals talk to the API directly.

## Several sessions at once

You can run several `veil claude` sessions, and a `veil proxy` next to them. Their proxies share
the encrypted history. Avoid having the same conversation open in two of them: each one then keeps
repeating what it sent itself and doesn't see the other's newer turns.

## What it does

- Translates prompts, file contents, tool output, tool descriptions and the system prompt. Terms you
  listed as sensitive are generalized; the proxy can't ask first.
- Restores text and tool calls as they stream in. Files are written with your real details.
- Sends earlier turns back exactly as the model wrote them. It keeps an encrypted record for that
  (`proxy/history.db` in veil's data directory, for 30 days). A forked session (`--fork-session`)
  reads its parent's record.
- Translates MCP tool names (`mcp__server__tool`) that hold one of your details, and maps the
  model's tool calls back to the real name. See [MCP tool names](#mcp-tool-names).
- Refuses instead of guessing. If something can't be translated safely, Claude Code shows an error
  that starts with `veil:` and names the place, never the value, and nothing is sent.
- Logs routes, status codes and counts. Never text. `veil claude` writes this log
  [to a file](sandbox.md#the-log); `veil proxy` prints it.

## MCP tool names

You choose the names of MCP servers, so one can hold your name: `mcp__jane-doe-dev__push`. The
proxy sends `mcp__alex-smith-dev__push` instead, the same name it writes wherever the text mentions
the tool, and gives Claude Code the real one back when the model calls it.

Sometimes that name can't be used: another tool already has it, it is longer than the 64 characters
the API allows, or it isn't a valid name. It is then cut or numbered
(`mcp__alex-smith-dev__push_2`). The number says nothing about your details. The choice is kept for
the conversation, so a tool that connects later doesn't rename one that was already sent. Another
conversation can number two clashing tools the other way round if they appear in a different order.

## On, off and unprotected

The proxy translates for as long as it runs. `veil on`, `veil off` and `veil toggle` are the
clipboard switch and never change it. `veil status` shows the clipboard on one line and the proxy
on the next; its exit code describes the clipboard only. It looks at ports 8787 and 8788, so a
proxy on another port is not listed. That includes the proxies of `veil claude`.

No request can switch translation off. The proxy refuses any request that carries an `x-veil`
header (its own token header, `x-veil-token`, is the exception) and sends nothing.

To send your real details on purpose there are two commands. Both ask you to type a word at a
terminal, and agent-guard denies both to agents.

**A new unprotected session.**

```bash
veil bypass         # type: unprotected
```

This starts `claude` as a new conversation, without a proxy address on this machine and without
veil's header. It takes no Claude Code options, so `--resume`, `--continue` and `--fork-session`
are refused: they would send an earlier conversation with your real details. Don't use `/resume`
inside that session for the same reason; veil can't block it there. If your Claude Code settings
file sets `ANTHROPIC_BASE_URL` to the proxy, the session's requests are refused.

**A passthrough proxy**, which forwards requests and answers unchanged:

```bash
veil passthrough --for 30m           # type: passthrough. 1m to 24h; without --for, until Control+C
eval "$(veil passthrough env)"       # in another terminal
claude
```

It is a separate process on port 8788 with a token made at each start, so a session pointed at
the translating proxy can't reach it. It doesn't read your persona or key. Its mode can't be
changed while it runs, and it exits when the time is up.

## If the proxy stops

With `veil claude`, the proxy is part of the same program. If it fails, veil ends Claude Code and
says that the proxy stopped. No notification is shown.

With `veil proxy`, requests from its sessions fail. Nothing retries against the API directly or removes
`ANTHROPIC_BASE_URL`. If `veil proxy` crashes, is killed or its terminal is closed, a small
second process shows a critical notification. Stopping it with Control+C shows none. Start
`veil proxy` again; don't unset the variable in a session that was using it.

## Limits

- **Experimental.** Tested on macOS with Claude Code 2.1.358 in `-p` mode, against the real API and a
  fake one: reading and writing files, shell commands, resuming a session. Not yet tested in long
  interactive sessions. `veil claude` has only been tested against a fake API
  ([details](sandbox.md#what-has-been-tested)).
- **A short fake that is also a word damages text and code.** With the fake initials `AS`, the
  model's `import numpy as np` is restored as `import numpy jd np`. Pick fakes that aren't
  words: `veil persona check` warns (W116) about common ones. If you keep one, put it in
  `never_reverse`; replies then keep the fake.
- The model reasons about the persona. Ask how many letters your name has, and it counts the fake's.
- Images and PDFs are sent as they are. `files=` in the log counts them.
- Your account, your IP address and the way you write still identify you to the provider.
- If a file really contains one of the persona's fake names, an edit can turn it into your real
  detail. `already_fake=` in the log counts such places in what was sent.
- A shell command is refused when the real value would change its meaning (a space or a quote that
  the fake value doesn't have).
- A tool that isn't from an MCP server and has one of your details in its name makes every request
  fail.
- After `veil persona edit`, restart the proxy (for `veil claude`, quit and start it again).
- A forked session finds its parent's record through the thinking blocks and tool calls it
  repeats. A conversation with neither (thinking off, no tools) is translated again, as are
  conversations recorded by an earlier version.
- Claude Code only, through the Anthropic API. Bedrock and Vertex aren't supported.
