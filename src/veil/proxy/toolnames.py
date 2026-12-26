"""Claude Code's own tool names, which are the same for everyone (#22).

A persona word can occur in one: with "Search" → "Ranking", `WebSearch` would become `WebRanking`.
In a tool's `name` that was refused, so no request at all could be sent; in the prompt it would
tell the model to call a tool that doesn't exist.

- As a tool's name, a name in this list passes the last check.
- In text, a name made of several words (`WebSearch`) is kept, as if it were in `never_translate`.
  Single words (`Read`, `Skill`) are translated in text: they can be a real surname.

The list is fixed, so a name veil doesn't know is still checked. Names from MCP servers
(`mcp__…`) are chosen by the user and are never in it.
"""

import dataclasses
import re

from veil.engine.matcher import Engine
from veil.text.normalize import canon

BUILTIN_TOOLS = frozenset(
    """
    Agent AskUserQuestion Bash BashOutput Config CronCreate CronDelete CronList
    DeferredToolPlaceholder Edit
    EnterPlanMode EnterWorktree ExitPlanMode ExitWorktree Glob Grep KillShell LSP ListAgents
    ListMcpResourcesTool LS Monitor MultiEdit NotebookEdit NotebookRead PowerShell
    PublishPlugin PushNotification Read ReadMcpResourceTool RemoteTrigger ReportFindings
    SavePlugin ScheduleWakeup SendMessage SendUserFile ShareOnboardingGuide Skill SlashCommand
    StructuredOutput Task TaskCreate TaskGet TaskList TaskOutput TaskStop TaskUpdate TeamCreate
    TeamDelete TodoRead TodoWrite ToolSearch WebFetch WebSearch Workflow Write
    """.split()  # noqa: SIM905 - one name per word reads better
)
_SEVERAL_WORDS = re.compile(r"[A-Z][a-z]+(?:[A-Z][a-z]+)+")


def keep_tool_names(engine: Engine) -> Engine:
    """`engine`, with the names of several words left alone in text, in both directions. A name
    that occurs in one of the persona's own forms is not kept: the persona comes first."""
    lexicon = engine.lexicon
    forms = {canon(f.variant.real) for f in (*lexicon.forward, *lexicon.reverse)}
    names = {canon(name) for name in BUILTIN_TOOLS if _SEVERAL_WORDS.fullmatch(name)}
    kept = {name for name in names if not any(name in form for form in forms)}
    never = lexicon.never_translate | kept
    return Engine(dataclasses.replace(lexicon, never_translate=never))
