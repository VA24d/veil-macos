# The Claude Code proxy (experimental)

`veil proxy` runs on your machine between Claude Code and the Anthropic API. Your real details are
replaced in everything Claude Code sends (prompts, file contents, tool output) and put back in what
it receives, so it edits your real files while the API sees the persona.

```bash
veil proxy          # in one terminal; Control+C stops it
eval "$(veil env)"  # in another one
claude
```

`veil env` sets `ANTHROPIC_BASE_URL` and a header with a local token for that terminal only. Other
terminals talk to the API directly.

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
- Logs routes, status codes and counts. Never text.

## MCP tool names

You choose the names of MCP servers, so one can hold your name: `mcp__jane-doe-dev__push`. The
proxy sends `mcp__alex-smith-dev__push` instead, the same name it writes wherever the text mentions
the tool, and gives Claude Code the real one back when the model calls it.

Sometimes that name can't be used: another tool already has it, it is longer than the 64 characters
the API allows, or it isn't a valid name. It is then cut or numbered
(`mcp__alex-smith-dev__push_2`). The number says nothing about your details. The choice is kept for
the conversation, so a tool that connects later doesn't rename one that was already sent. Another
conversation can number two clashing tools the other way round if they appear in a different order.

## Limits

- **Experimental.** Tested on macOS with Claude Code 2.1.358 in `-p` mode, against the real API and a
  fake one: reading and writing files, shell commands, resuming a session. Not yet tested in long
  interactive sessions.
- **A short fake that is also a word damages text and code.** With the fake initials `AS`, the
  model's `import numpy as np` is restored as `import numpy jd np`. Pick fakes that aren't
  words: `veil persona check` warns (W116) about common ones. If you keep one, put it in
  `never_reverse`; replies then keep the fake.
- The model reasons about the persona. Ask how many letters your name has, and it counts the fake's.
- It translates for as long as it runs. `veil off` doesn't change that; stop the proxy instead.
- Images and PDFs are sent as they are. `files=` in the log counts them.
- Your account, your IP address and the way you write still identify you to the provider.
- If a file really contains one of the persona's fake names, an edit can turn it into your real
  detail. `already_fake=` in the log counts such places in what was sent.
- A shell command is refused when the real value would change its meaning (a space or a quote that
  the fake value doesn't have).
- A tool that isn't from an MCP server and has one of your details in its name makes every request
  fail.
- After `veil persona edit`, restart the proxy.
- A forked session finds its parent's record through the thinking blocks and tool calls it
  repeats. A conversation with neither (thinking off, no tools) is translated again, as are
  conversations recorded by an earlier version.
- Claude Code only, through the Anthropic API. Bedrock and Vertex aren't supported.
