"""What `veil claude` refuses in addition: a request that makes the API contact another host.

Claude Code is in a sandbox whose only address is the proxy. The API could still carry data out for
a command in there: it fetches web pages, images by URL and MCP servers when a request says so. The
sign-in belongs to the user, so other data of the account stays closed as well. Claude Code 2.1.358
needs none of this. `web_search` stays: its queries go to a search engine, not to a chosen host.
"""

import re

from veil.proxy.contracts import Json, Refused

READABLE = re.compile(r"/api/hello|/v1/models(?:/[A-Za-z0-9._-]+)?")
# Tools that the API runs itself, or that the client runs under a name the API knows.
_TOOLS = re.compile(
    r"custom|(?:web_search|tool_search_tool_[a-z0-9]+|advisor|bash|text_editor|memory|computer)"
    r"(?:_20[0-9]{6})?"
)


def check_request(body: Json) -> None:
    if not isinstance(body, dict):
        return  # refused later, by its shape
    if body.get("mcp_servers"):
        raise Refused("`veil claude` doesn't let the API connect to MCP servers")
    tools = body.get("tools")
    for tool in tools if isinstance(tools, list) else ():
        kind = tool.get("type", "custom") if isinstance(tool, dict) else "custom"
        if not (isinstance(kind, str) and _TOOLS.fullmatch(kind)):
            raise Refused("`veil claude` doesn't know this kind of API tool")
    _check_sources(body.get("messages"))
    _check_sources(body.get("system"))


def _check_sources(value: Json) -> None:
    """Anywhere in the content, in whatever shape it is given."""
    waiting = [value]
    while waiting:
        item = waiting.pop()
        if isinstance(item, list):
            waiting += item
        elif isinstance(item, dict):
            source = item.get("source")
            if isinstance(source, dict) and (source.get("type") == "url" or "url" in source):
                raise Refused("`veil claude` doesn't let the API fetch a URL")
            call = item.get("type") in ("tool_use", "server_tool_use")
            # A call's input is data, whatever it looks like.
            waiting += [v for k, v in item.items() if not (call and k == "input")]
