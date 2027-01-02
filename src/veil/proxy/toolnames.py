"""Tool names: Claude Code's own (#22), and those of MCP servers (#24).

A persona word can occur in one: with "Search" → "Ranking", `WebSearch` would become `WebRanking`.
In a tool's `name` that was refused, so no request at all could be sent; in the prompt it would
tell the model to call a tool that doesn't exist.

- As a tool's name, a name in this list passes the last check.
- In text, a name made of several words (`WebSearch`) is kept, as if it were in `never_translate`.
  Single words (`Read`, `Skill`) are translated in text: they can be a real surname.

The list is fixed, so a name veil doesn't know is still checked.

**MCP names** (`mcp__server__tool`) are chosen by the user, so a persona word in one is
translated, and the reply's `tool_use.name` is mapped back exactly. The name sent is the
engine's own translation, which is what the same name becomes in text, in tool arguments and in
streamed replies, so those agree without anything more. Where that can't be used (it is taken by
another tool, longer than 64 characters, or not a valid name) the name is cut and numbered
(`_2`), and the engine gets a form for the whole name so text still agrees both ways.

- A name that holds no real detail is sent as it is, and takes precedence: if it is the fake of
  another tool's name, the other one is numbered.
- The number says nothing about the real name. A hash of it would let the provider test guesses.
- The choice is kept in the history for the conversation, so a tool that appears later can't
  move a name that was already sent.
- A name with no safe form is left alone, and the last check refuses the request.
"""

import dataclasses
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache

from veil.engine.forms import Form, Variant
from veil.engine.matcher import Engine, RawMatch
from veil.persona.model import Entity, EntityKind, Policy
from veil.proxy.contracts import History, Refused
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

MCP_PREFIX = "mcp__"
_MAX_NAME = 64  # the API takes `^[a-zA-Z0-9_-]{1,64}$`
_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
_NOT_NAME = re.compile(r"[^A-Za-z0-9_-]+")
_TRIES = 1000
_NAME_ENTITY = Entity(
    id="tools.name",
    sources=("tools.name",),
    kind=EntityKind.TEXT,
    role="tool_name",
    real_forms=(),
    fake_forms=(),
    policy=Policy.SWAP,
    needs_generation=False,
    reversible=True,
    contexts=(),
    allow_short=True,
    meta=(),
)


def keep_tool_names(engine: Engine) -> Engine:
    """`engine`, with the names of several words left alone in text, in both directions. A name
    that occurs in one of the persona's own forms is not kept: the persona comes first."""
    lexicon = engine.lexicon
    forms = {canon(f.variant.real) for f in (*lexicon.forward, *lexicon.reverse)}
    names = {canon(name) for name in BUILTIN_TOOLS if _SEVERAL_WORDS.fullmatch(name)}
    kept = {name for name in names if not any(name in form for form in forms)}
    never = lexicon.never_translate | kept
    return Engine(dataclasses.replace(lexicon, never_translate=never))


@dataclass(frozen=True, slots=True)
class ToolNames:
    """The MCP names of one request, and the engine that agrees with them."""

    engine: Engine
    sent: dict[str, str]  # real name → the name sent

    def __repr__(self) -> str:
        return f"ToolNames({len(self.sent)})"

    @property
    def real(self) -> dict[str, str]:
        """The name sent → real name, to restore the reply."""
        return {sent: real for real, sent in self.sent.items()}

    def outside(self, text: str, matches: list[RawMatch]) -> list[RawMatch]:
        """`matches` without those inside a tool name that `engine` replaces as a whole: a
        sensitive term generalized there first would leave a different name."""
        if not matches:
            return matches
        names = [
            m
            for m in self.engine.forward_matcher.find(text)
            if m.form.entity.role == _NAME_ENTITY.role
        ]
        return [m for m in matches if not any(n.start < m.end and m.start < n.end for n in names)]


def map_tool_names(
    names: Iterable[str],
    engine: Engine,
    history: History,
    scope: str,
    clean: Callable[[str], bool],
) -> ToolNames:
    """The name to send for each MCP name in `names`. `clean(text)` says that `text` holds no
    real detail."""
    sent: dict[str, str] = {}
    new = []
    for name in {n for n in names if n.startswith(MCP_PREFIX)}:
        earlier = history.sent(f"{scope}\0tool", name)
        if earlier is None:
            new.append(name)
        else:
            sent[name] = earlier
    used = set(sent.values())
    # Names that go as they are choose first: nothing else can be called what they are.
    for changed, name in sorted((not clean(n), n) for n in new):
        base = name
        if changed:
            safe = Engine.generalize(name, engine.sensitive(name))
            base = _NOT_NAME.sub("_", engine.forward(safe))
        chosen = _free_name(name, base, used, history, scope, clean)
        if chosen is None:
            if not changed:  # it would go as it is, and be two tools
                raise Refused("veil: two tool names can't be told apart; request not sent")
            continue  # the last check refuses it
        sent[name] = chosen
        used.add(chosen)
        history.remember_sent(f"{scope}\0tool", name, chosen)
        history.remember_sent(f"{scope}\0taken", chosen, name)
    return ToolNames(_with_names(engine, sent), sent)


def _free_name(
    name: str,
    base: str,
    used: set[str],
    history: History,
    scope: str,
    clean: Callable[[str], bool],
) -> str | None:
    for n in range(1, _TRIES):
        suffix = "" if n == 1 else f"_{n}"
        if n == 1 and base == name:
            candidate = name  # as it came, whatever its length
        else:
            candidate = base[: _MAX_NAME - len(suffix)] + suffix
            if not _NAME.fullmatch(candidate):
                return None
        if candidate in used or history.sent(f"{scope}\0taken", candidate) not in (None, name):
            continue
        if clean(candidate):  # cutting or numbering must not bring a real detail in
            return candidate
    return None


def _with_names(engine: Engine, sent: dict[str, str]) -> Engine:
    """`engine`, unchanged when its own translation gives every name and takes it back.
    Otherwise with a form per name, which wins over the persona's shorter forms inside it."""
    back = {new: real for real, new in sent.items() if engine.reverse(new) != real}
    if not back and all(engine.forward(real) == new for real, new in sent.items()):
        return engine
    changed = {real: new for real, new in sent.items() if real != new}
    back |= {new: real for real, new in changed.items()}
    return _extended(engine, tuple(sorted(changed.items())), tuple(sorted(back.items())))


@lru_cache(maxsize=8)  # a conversation repeats the same names every request
def _extended(
    engine: Engine, forward: tuple[tuple[str, str], ...], back: tuple[tuple[str, str], ...]
) -> Engine:
    lexicon = engine.lexicon
    return Engine(
        dataclasses.replace(
            lexicon,
            forward=(*(_form(real, new) for real, new in forward), *lexicon.forward),
            reverse=(*(_form(new, real) for new, real in back), *lexicon.reverse),
        )
    )


def _form(match: str, replacement: str) -> Form:
    variant = Variant(match, replacement, ((match, replacement),), "declared")
    return Form(variant, _NAME_ENTITY)
