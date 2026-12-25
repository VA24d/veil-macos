"""A local proxy between Claude Code and the Anthropic API (v0.2, design in #70).

    requests.py   walks a request and translates it, real → fake, then checks what is left
    responses.py  restores a response, fake → real, streaming or not
    history.py    what was sent for each text, and what the model wrote (encrypted)
    contracts.py  the types these three share
    app.py        routes, local token, forwarding

Only `veil proxy` and `veil env` may import this package: its HTTP dependencies must not slow
the clipboard commands down.
"""
