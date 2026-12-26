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
  (`proxy/history.db` in veil's data directory, for 30 days).
- Refuses instead of guessing. If something can't be translated safely, Claude Code shows an error
  that starts with `veil:` and names the place, never the value, and nothing is sent.
- Logs routes, status codes and counts. Never text.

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
- An MCP tool whose name contains one of your details makes every request fail. Rename its server.
- After `veil persona edit`, restart the proxy. A forked session (`--fork-session`) starts without
  the record of earlier turns.
- Claude Code only, through the Anthropic API. Bedrock and Vertex aren't supported.
