"""A local proxy between Claude Code and the Anthropic API (v0.2, design in #70).

    requests.py   walks a request and translates it, real → fake, then checks what is left
    responses.py  restores a response, fake → real, streaming or not
    history.py    what was sent for each text, and what the model wrote (encrypted)
    contracts.py  the types these three share
    app.py        routes, local token, forwarding
    passthrough.py, bypass.py   the two ways to work unprotected (#25)
    probe.py, watchdog.py       `veil status`; the notification when the proxy dies

The clipboard commands don't import this package: its HTTP dependencies must not slow them down.
`veil status` imports `probe.py` only.
"""
