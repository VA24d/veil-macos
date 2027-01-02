"""proxy/requests.py: real → fake for one request body (design #70 §5), synthetic persona only.

Oracles: the design's section 2 example, the engine itself (`forward`), the brief's rows one by
one, and for the property test a list of planted real strings that must not survive anywhere
outside the places that are exempt by construction.
"""

import copy
import json

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tests.unit.test_matcher import FIXTURE, lexicon_from
from veil.engine.matcher import Engine
from veil.errors import VeilError
from veil.persona import canary
from veil.proxy.contracts import Chain, MemoryHistory, Refused
from veil.proxy.requests import MAX_DEPTH, Outgoing, translate_request

ENGINE = Engine(lexicon_from(FIXTURE.read_text(encoding="utf-8")))
SCOPE = "session-1"
BILLING = "x-anthropic-billing-header: cc_version=2.1.358.abc; cc_entrypoint=cli; cch=00000;"
SOURCE = FIXTURE.read_text(encoding="utf-8")
GITLAB_LINE = '  gitlab:      { real: "", fake: "" }'
EXTRA = "quux-handle"  # a detail added to the persona in the middle of a conversation


@pytest.fixture(scope="module")
def engine() -> Engine:
    return Engine(lexicon_from(SOURCE))


@pytest.fixture(scope="module")
def engine_plus() -> Engine:
    assert GITLAB_LINE in SOURCE
    return Engine(
        lexicon_from(
            SOURCE.replace(GITLAB_LINE, f"  gitlab: {{ real: {EXTRA}, fake: zork-handle }}")
        )
    )


@pytest.fixture(scope="module")
def reals(engine) -> list[str]:
    """Every real spelling in the lexicon that is long enough to be told from a message word."""
    forms = {r for f in engine.lexicon.forward for r, _ in f.variant.spellings}
    return sorted(f for f in forms if len(f) >= 5 and not f.isdigit())


def run(body, engine, history=None, scope=SCOPE) -> Outgoing:
    return translate_request(
        body, engine, history if history is not None else MemoryHistory(), scope
    )


def user(*blocks, role="user") -> dict:
    return {"role": role, "content": list(blocks)}


def text(value: str, **extra) -> dict:
    return {"type": "text", "text": value, **extra}


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=True)


def refused(body, engine, history=None) -> str:
    with pytest.raises(Refused) as caught:
        run(body, engine, history)
    return str(caught.value)


def no_values(message: str, reals) -> None:
    assert "veil:" in message
    for real in reals:
        assert real.lower() not in message.lower(), real


# ── the design's example (section 2) ──────────────────────────────────────────


class TestDesignExample:
    def test_whole_session(self, engine):
        history = MemoryHistory()
        history.remember_input(SCOPE, "toolu_01", {"file_path": "/home/alexs/thesis/resume.tex"})
        body = {
            "model": "claude-sonnet-5-6",
            "max_tokens": 1024,
            "system": [
                text(BILLING),
                text("Working directory: /home/janed/thesis\nGit user: Jane Doe"),
            ],
            "messages": [
                user(text("Fix the author name in resume.tex, it should say Jane Doe")),
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_01",
                            "name": "Read",
                            "input": {"file_path": "/home/janed/thesis/resume.tex"},
                        }
                    ],
                },
                user(
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_01",
                        "content": "\\author{Jane Doe}   \\email{jane.doe@xyz.example.test}",
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_02",
                        "is_error": True,
                        "content": "cat: /home/janed/thesis/resume.tex: No such file or directory",
                    },
                ),
            ],
        }
        out = run(body, engine, history)
        sent = out.body
        assert sent["system"][0]["text"] == BILLING
        assert sent["system"][1]["text"] == (
            "Working directory: /home/alexs/thesis\nGit user: Alex Smith"
        )
        assert sent["messages"][0]["content"][0]["text"] == (
            "Fix the author name in resume.tex, it should say Alex Smith"
        )
        assert sent["messages"][1]["content"][0]["input"] == {
            "file_path": "/home/alexs/thesis/resume.tex"
        }
        results = sent["messages"][2]["content"]
        assert (
            results[0]["content"] == "\\author{Alex Smith}   \\email{alex.smith@abc.example.test}"
        )
        assert results[1]["content"] == (
            "cat: /home/alexs/thesis/resume.tex: No such file or directory"
        )
        assert out.translated == 5  # three texts and the result strings, plus the replayed input
        assert out.generalized == out.ambiguous == out.passed_binary == 0
        assert "Jane" not in dump(sent)
        assert "janed" not in dump(sent)


# ── the rows of the brief ─────────────────────────────────────────────────────


class TestSystem:
    def test_string(self, engine):
        out = run({"system": "Git user: Jane Doe", "messages": []}, engine)
        assert out.body["system"] == "Git user: Alex Smith"

    def test_attribution_only_when_first_single_line_and_prefixed(self, engine):
        real = BILLING + " Jane Doe"  # a real form inside, so a translation would show
        body = {"system": [text(real), text(real)], "messages": []}
        out = run(body, engine).body["system"]
        assert out[0]["text"] == real  # first, one line, prefixed: left alone
        assert out[1]["text"] == BILLING + " Alex Smith"  # the same text elsewhere: translated
        for variant in (real + "\n", "\n" + real, "note " + real, real + "\nmore"):
            first = run({"system": [text(variant)], "messages": []}, engine).body["system"][0]
            assert "Jane" not in first["text"], variant

    def test_other_system_block_fields_are_still_checked(self, engine):
        body = {"system": [text(BILLING, extra="Jane Doe")], "messages": []}
        assert "untranslated detail" in refused(body, engine)


class TestMessages:
    def test_user_text_string_content_and_system_role(self, engine):
        body = {
            "messages": [
                {"role": "user", "content": "Jane Doe here"},
                {"role": "system", "content": "Git user: Jane Doe"},
                user(text("janed"), role="system"),
            ]
        }
        sent = run(body, engine).body["messages"]
        assert sent[0]["content"] == "Alex Smith here"
        assert sent[1]["content"] == "Git user: Alex Smith"
        assert sent[2]["content"] == [text("alexs")]

    def test_tool_result_string_blocks_and_nested(self, engine):
        body = {
            "messages": [
                user(
                    {"type": "tool_result", "tool_use_id": "t1", "content": "Jane Doe"},
                    {
                        "type": "tool_result",
                        "tool_use_id": "t2",
                        "content": [
                            text("by Jane Doe"),
                            {"type": "tool_reference", "tool_name": "Read"},
                            {
                                "type": "tool_result",
                                "tool_use_id": "t3",
                                "content": [text("janed")],
                            },
                        ],
                    },
                )
            ]
        }
        a, b = run(body, engine).body["messages"][0]["content"]
        assert a["content"] == "Alex Smith"  # a string stays a string
        assert b["content"][0] == text("by Alex Smith")  # a list stays a list
        assert b["content"][1] == {"type": "tool_reference", "tool_name": "Read"}
        assert b["content"][2]["content"] == [text("alexs")]

    def test_document_text_source_title_context(self, engine):
        doc = {
            "type": "document",
            "title": "Jane Doe CV",
            "context": "written by janed",
            "citations": {"enabled": True},
            "source": {"type": "text", "media_type": "text/plain", "data": "Jane Doe, CSE"},
        }
        bare = {"type": "document", "title": None, "source": {"type": "content", "content": "Jane"}}
        sent = run({"messages": [user(doc, bare)]}, engine).body["messages"][0]["content"]
        assert sent[0]["title"] == "Alex Smith CV"
        assert sent[0]["context"] == "written by alexs"
        assert sent[0]["citations"] == {"enabled": True}
        assert sent[0]["source"]["data"] == "Alex Smith, CSE"
        assert sent[1]["title"] is None  # null stays null
        assert sent[1]["source"]["content"] == "Jane".replace("Jane", engine.forward("Jane"))

    def test_content_document_source_with_blocks(self, engine):
        doc = {"type": "document", "source": {"type": "content", "content": [text("Jane Doe")]}}
        sent = run({"messages": [user(doc)]}, engine).body["messages"][0]["content"][0]
        assert sent["source"]["content"] == [text("Alex Smith")]

    def test_base64_images_and_documents_pass_and_count(self, engine):
        data = "QUJD" + "Jane" + "RA=="  # base64 text can hold anything letter-like
        image = {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": data},
        }
        pdf = {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": data},
        }
        nested = {"type": "tool_result", "tool_use_id": "t", "content": [image]}
        body = {"messages": [user(image, pdf, nested)]}
        out = run(body, engine)
        assert out.passed_binary == 3
        assert out.body == body

    def test_url_source_is_last_checked(self, engine):
        image = {"type": "image", "source": {"type": "url", "url": "https://x.test/janed.png"}}
        assert "untranslated detail" in refused({"messages": [user(image)]}, engine)


class TestAssistant:
    def tool_call(self, **fields) -> dict:
        return {"type": "tool_use", "id": "toolu_9", "name": "Read", "input": {}, **fields}

    def test_text_replay_by_position_or_translate(self, engine):
        history = MemoryHistory()
        first = user(text("Say thanks"))
        before = Chain()
        before.add_message(first)
        history.remember_text(SCOPE, before.digest, "Thanks, Doe.", "Thanks, Smith.")
        body = {"messages": [first, {"role": "assistant", "content": [text("Thanks, Doe.")]}]}
        out = run(body, engine, history)
        assert out.body["messages"][1]["content"][0]["text"] == "Thanks, Smith."
        # unknown to the store: translated like any other text
        other = {"messages": [user(text("Hi")), {"role": "assistant", "content": "Doe said hi"}]}
        assert run(other, engine, history).body["messages"][1]["content"] == "Smith said hi"

    def test_thanks_doe_two_originals_by_position(self, engine):
        history = MemoryHistory()
        turns = [user(text("one")), user(text("two"))]
        for turn, original in zip(turns, ["Thanks, Smith.", "Thanks, Doe."], strict=True):
            before = Chain()
            for message in ([] if turn is turns[0] else [turns[0], REPLY]) + [turn]:
                before.add_message(message)
            history.remember_text(SCOPE, before.digest, "Thanks, Doe.", original)
        body = {"messages": [turns[0], REPLY, turns[1], REPLY]}
        sent = run(body, engine, history).body["messages"]
        assert sent[1]["content"][0]["text"] == "Thanks, Smith."
        assert sent[3]["content"][0]["text"] == "Thanks, Doe."

    def test_tool_use_replayed_by_id(self, engine):
        history = MemoryHistory()
        history.remember_input(SCOPE, "toolu_9", {"command": "ls Smith"})
        call = self.tool_call(input={"command": "ls Doe"})
        sent = run({"messages": [{"role": "assistant", "content": [call]}]}, engine, history)
        block = sent.body["messages"][0]["content"][0]
        assert block == {**call, "input": {"command": "ls Smith"}}  # name and id unchanged

    def test_tool_use_unknown_translates_every_string_value_not_keys(self, engine):
        call = self.tool_call(
            input={"path": "/home/janed/x", "n": 3, "opts": {"who": ["Jane Doe", None, True]}}
        )
        sent = run({"messages": [{"role": "assistant", "content": [call]}]}, engine)
        block = sent.body["messages"][0]["content"][0]
        assert block["input"] == {
            "path": "/home/alexs/x",
            "n": 3,
            "opts": {"who": ["Alex Smith", None, True]},
        }
        key = self.tool_call(input={"Jane": 1})
        assert "untranslated detail" in refused(
            {"messages": [{"role": "assistant", "content": [key]}]}, engine
        )

    def test_thinking_is_byte_identical(self, engine):
        thinking = {"type": "thinking", "thinking": "Jane Doe asked", "signature": "sig-Jane"}
        redacted = {"type": "redacted_thinking", "data": "janed Jane Doe"}
        body = {"messages": [{"role": "assistant", "content": [thinking, redacted, text("ok")]}]}
        out = run(body, engine).body
        assert dump(out["messages"][0]["content"][:2]) == dump([thinking, redacted])

    def test_server_blocks_unchanged(self, engine):
        server = {"type": "server_tool_use", "id": "srvtoolu_1", "name": "web_search"}
        server["input"] = {"query": "Jane Doe"}
        result = {
            "type": "web_search_tool_result",
            "tool_use_id": "srvtoolu_1",
            "content": [
                {"type": "web_search_result", "title": "Jane Doe", "url": "https://a.test"}
            ],
        }
        body = {"messages": [{"role": "assistant", "content": [server, result, text("done")]}]}
        out = run(body, engine).body
        assert dump(out["messages"][0]["content"][:2]) == dump([server, result])

    def test_user_role_thinking_is_not_exempt(self, engine):
        block = {"type": "thinking", "thinking": "Jane Doe", "signature": "s"}
        assert "untranslated detail" in refused({"messages": [user(block)]}, engine)


REPLY = {"role": "assistant", "content": [text("Thanks, Doe.")]}


class TestTools:
    def tool(self, schema, **fields) -> dict:
        return {
            "name": "edit",
            "description": "Edit for Jane Doe",
            "input_schema": schema,
            **fields,
        }

    def test_descriptions_at_any_depth_and_property_named_description(self, engine):
        schema = {
            "type": "object",
            "description": "Owner janed",
            "properties": {
                "description": {"type": "string", "description": "Jane Doe's text"},
                "deep": {
                    "type": "array",
                    "items": {
                        "anyOf": [{"type": "string", "description": "home of janed"}],
                    },
                },
            },
            "required": ["description"],
        }
        sent = run({"tools": [self.tool(schema, defer_loading=True)]}, engine).body["tools"][0]
        assert sent["description"] == "Edit for Alex Smith"
        assert sent["defer_loading"] is True
        got = sent["input_schema"]
        assert got["description"] == "Owner alexs"
        assert got["properties"]["description"] == {
            "type": "string",
            "description": "Alex Smith's text",
        }
        assert got["properties"]["deep"]["items"]["anyOf"][0]["description"] == "home of alexs"
        assert got["required"] == ["description"]
        assert list(got["properties"]) == ["description", "deep"]

    def test_names_and_keys_are_never_translated(self, engine):
        named = self.tool({"type": "object"}, name="Jane Doe")
        message = refused({"tools": [named]}, engine)
        assert message.endswith("at tools[0].name; request not sent")
        keyed = self.tool({"type": "object", "properties": {"janed": {"type": "string"}}})
        message = refused({"tools": [keyed]}, engine)
        assert "tools[0].input_schema.properties.<key>" in message

    def test_string_property_value_named_description_is_not_a_description(self, engine):
        schema = {"type": "object", "properties": {"description": "Jane Doe"}}
        assert "untranslated detail" in refused({"tools": [self.tool(schema)]}, engine)

    def test_null_description(self, engine):
        tool = {"name": "x", "description": None, "input_schema": {"type": "object"}}
        assert run({"tools": [tool]}, engine).body["tools"] == [tool]


# ── structure, memory, determinism ────────────────────────────────────────────


def full_body() -> dict:
    return {
        "model": "claude-sonnet-5-6",
        "stream": True,
        "zzz_unknown": {"b": [1, 2.5, None, {"deep": "plain"}], "a": False},
        "system": [text(BILLING), text("Working in /home/janed", cache_control={"type": "ephemeral"})],
        "tools": [
            {
                "name": "Read",
                "description": "Reads for Jane Doe",
                "input_schema": {"type": "object", "properties": {"f": {"type": "string"}}},
            }
        ],
        "metadata": {"user_id": "user_janed_account"},
        "messages": [
            user(text("Hi, I am Jane Doe", cache_control={"type": "ephemeral"})),
            {"role": "assistant", "content": [text("Hello"), {"type": "tool_use", "id": "toolu_a", "name": "Read", "input": {"f": "/home/janed/x"}}]},
            user({"type": "tool_result", "tool_use_id": "toolu_a", "content": "janed"}),
        ],
        "max_tokens": 10,
    }  # fmt: skip


AUTO_MODE = {
    "messages": [{"role": "user", "content": "hi"}],
    "safeguards": [
        {
            "type": "dangerous_tool_use",
            "classifier_context": {
                "v": 1,
                "home_dir": "/home/janed",
                "restricted": False,
                "git_state": {"root": None, "branch": "jane-doe/fix"},
                "rules": {"Read(/home/janed/**)": ["cliArg"]},
            },
        }
    ],
}


class TestAutoMode:
    """Claude Code's auto mode (its default since 2.1.35x) describes the session in `safeguards`."""

    def test_it_is_translated_keys_included(self, engine):
        out = run(AUTO_MODE, engine).body["safeguards"][0]["classifier_context"]
        assert out["home_dir"] == "/home/alexs"
        assert out["git_state"]["branch"] == "alex-smith/fix"
        assert out["rules"] == {"Read(/home/alexs/**)": ["cliArg"]}
        assert (out["v"], out["restricted"], out["git_state"]["root"]) == (1, False, None)

    def test_two_keys_that_become_one_are_refused(self, engine):
        body = copy.deepcopy(AUTO_MODE)
        body["safeguards"][0] = {"/home/janed": 1, "/home/alexs": 2}
        with pytest.raises(Refused):
            run(body, engine)


class TestStructure:
    def test_order_and_unknown_fields_survive(self, engine):
        body = {
            "zzz": {"b": [1, {"y": None}], "a": "plain"},
            "model": "m",
            "messages": [
                {
                    "content": [{"new_field": [1, 2], "type": "mystery", "text": "plain"}],
                    "role": "user",
                    "extra": {"k": True},
                }
            ],
            "metadata": {"user_id": "u", "other": 1},
        }
        out = run(body, engine).body
        assert out == body
        assert dump(out) == dump(body)  # same key order, same everything
        assert out is not body
        assert out["messages"][0] is not body["messages"][0]

    def test_input_is_not_mutated(self, engine):
        body = full_body()
        before = copy.deepcopy(body)
        out = run(body, engine).body
        assert body == before
        out["messages"][0]["content"][0]["text"] = "changed"
        out["tools"][0]["input_schema"]["properties"]["f"]["type"] = "changed"
        assert body == before

    def test_same_request_twice_is_byte_identical(self, engine):
        history = MemoryHistory()
        first = dump(run(full_body(), engine, history).body)
        assert dump(run(full_body(), engine, history).body) == first
        assert dump(run(full_body(), engine, MemoryHistory()).body) == first

    def test_a_new_turn_leaves_the_earlier_part_identical(self, engine):
        history = MemoryHistory()
        one = full_body()
        out1 = run(one, engine, history).body
        two = copy.deepcopy(one)
        two["messages"] += [
            {"role": "assistant", "content": [text("Done")]},
            user(text("Thanks, Doe.")),
        ]
        out2 = run(two, engine, history).body
        assert dump(out2["messages"][: len(out1["messages"])]) == dump(out1["messages"])
        for key in ("system", "tools", "metadata", "model"):
            assert dump(out2[key]) == dump(out1[key])
        assert out2["messages"][-1]["content"][0]["text"] == "Thanks, Smith."

    def test_remembers_even_when_nothing_changed(self, engine):
        history = MemoryHistory()
        run({"messages": [user(text("plain words"))]}, engine, history)
        assert history.sent(SCOPE, "plain words") == "plain words"

    def test_persona_edit_mid_conversation(self, engine, engine_plus):
        history = MemoryHistory()
        first = {"system": "home of janed", "messages": [user(text(f"my {EXTRA} and Jane"))]}
        out1 = run(first, engine, history)  # the new detail isn't known yet: sent as is
        assert f"my {EXTRA} and Alex" in dump(out1.body)
        second = copy.deepcopy(first)
        second["messages"] += [user(text(f"again {EXTRA}"))]
        out2 = run(second, engine_plus, history)  # the last check must not trip on the old block
        assert out2.body["system"] == out1.body["system"]
        assert out2.body["messages"][0] == out1.body["messages"][0]
        assert out2.body["messages"][1]["content"][0]["text"] == "again zork-handle"
        # a new conversation gets the new persona in full
        fresh = run(first, engine_plus, MemoryHistory())
        assert "zork-handle" in dump(fresh.body)
        assert EXTRA not in dump(fresh.body)

    def test_scopes_are_separate(self, engine):
        history = MemoryHistory()
        run({"system": "Jane Doe"}, engine, history, scope="a")
        assert history.sent("b", "Jane Doe") is None

    def test_chain_follows_the_clients_blocks(self, engine):
        body = full_body()
        out = run(body, engine)
        expected = Chain()
        for message in body["messages"]:
            expected.add_message(message)
        assert out.chain.digest == expected.digest
        assert run({"model": "m"}, engine).chain.digest == Chain().digest  # no messages

    def test_exempt_opaque_strings(self, engine):
        body = {
            "metadata": {"user_id": "user_janed"},
            "messages": [
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "toolu_Jane", "name": "t", "input": {}}],
                },
                user({"type": "tool_result", "tool_use_id": "toolu_Jane", "content": "ok"}),
            ],
        }
        assert run(body, engine).body == body

    def test_id_elsewhere_is_not_exempt(self, engine):
        body = {"messages": [user({"type": "mystery", "id": "Jane Doe"})]}
        assert "untranslated detail" in refused(body, engine)


# ── counters ──────────────────────────────────────────────────────────────────


class TestCounts:
    def test_translated_generalized_ambiguous(self, engine):
        body = {
            "messages": [user(text("Jane Doe has asthma"), text("Alex Smith wrote"), text("hi"))]
        }
        out = run(body, engine)
        assert [b["text"] for b in out.body["messages"][0]["content"]] == [
            "Alex Smith has a chronic condition",
            "Alex Smith wrote",
            "hi",
        ]
        assert (out.translated, out.generalized, out.ambiguous) == (1, 1, 1)

    def test_remembered_text_is_not_counted_twice(self, engine):
        history = MemoryHistory()
        body = {"messages": [user(text("Jane Doe has asthma"))]}
        run(body, engine, history)
        again = run(body, engine, history)
        assert (again.translated, again.generalized, again.ambiguous) == (1, 0, 0)


# ── refusals ──────────────────────────────────────────────────────────────────


def deep(levels: int):
    value: object = "x"
    for _ in range(levels):
        value = {"a": value}
    return value


SHAPES = {
    "body is a list": [],
    "messages is a dict": {"messages": {}},
    "message is a string": {"messages": ["hi"]},
    "message has no role": {"messages": [{"content": "hi"}]},
    "message has no content": {"messages": [{"role": "user"}]},
    "content is a number": {"messages": [{"role": "user", "content": 3}]},
    "block is a number": {"messages": [user(5)]},
    "assistant block is a number": {"messages": [{"role": "assistant", "content": [5]}]},
    "text is a number": {"messages": [user({"type": "text", "text": 5})]},
    "tool_result content is a number": {"messages": [user({"type": "tool_result", "content": 5})]},
    "system is a number": {"system": 5},
    "system block is a string": {"system": ["x"]},
    "tools is a dict": {"tools": {}},
    "tool is a string": {"tools": ["x"]},
    "non-string key": {"zzz": {1: "a"}},
    "non-json value": {"zzz": (1, 2)},
    "too deep": {"zzz": deep(MAX_DEPTH + 1)},
    "too deep in a tool call": {
        "messages": [{"role": "assistant", "content": [{"type": "tool_use", "id": "t", "input": deep(MAX_DEPTH)}]}]
    },
    "too deep in a schema": {"tools": [{"name": "t", "input_schema": deep(MAX_DEPTH)}]},
}  # fmt: skip


class TestRefusals:
    @pytest.mark.parametrize("body", SHAPES.values(), ids=SHAPES.keys())
    def test_unexpected_shapes(self, body, engine, reals):
        no_values(refused(body, engine), reals)

    def test_deep_but_allowed(self, engine):
        body = {"zzz": deep(MAX_DEPTH - 1)}
        assert run(body, engine).body == body

    def test_unknown_field_names_the_place_not_the_value(self, engine, reals):
        body = {
            "messages": [
                user(text("ok"), {"type": "new", "new_field": "mail jane.doe@xyz.example.test"})
            ]
        }
        message = refused(body, engine)
        assert (
            message == "veil: untranslated detail at messages[0].content[1].<key>; request not sent"
        )
        no_values(message, reals)

    def test_key_with_a_real_form_is_never_in_the_path(self, engine, reals):
        for key in ("Jane Doe", "janed", "/home/janed/x"):
            body = {"messages": [user({"type": "new", key: {"deeper": 1}})]}
            message = refused(body, engine)
            assert message.endswith("at messages[0].content[0].<key>; request not sent")
            no_values(message, reals)
            nested = {"zzz": {key: {"a": 1}}}
            assert (
                refused(nested, engine)
                == "veil: untranslated detail at <key>.<key>; request not sent"
            )
            no_values(refused(nested, engine), reals)

    def test_unknown_parent_key_is_hidden_too(self, engine):
        body = {"zzz_unknown": {"inner": "Jane Doe"}}
        assert refused(body, engine) == "veil: untranslated detail at <key>.<key>; request not sent"

    def test_sensitive_term_in_unknown_field(self, engine):
        assert "untranslated detail" in refused({"zzz": "I have asthma"}, engine)

    def test_canary_anywhere_translated(self, engine):
        marker = canary.generate()
        for body in (
            {"system": f"note {marker}"},
            {"messages": [user(text(f"x {marker}"))]},
            {"messages": [{"role": "assistant", "content": [text(marker)]}]},
            {"messages": [user({"type": "tool_result", "tool_use_id": "t", "content": marker})]},
        ):
            message = refused(body, engine)
            assert "persona file" in message
            assert marker not in message

    def test_canary_in_remembered_text(self, engine):
        marker = canary.generate()
        history = MemoryHistory()
        history.remember_sent(SCOPE, f"x {marker}", "x safe")
        message = refused({"messages": [user(text(f"x {marker}"))]}, engine, history)
        assert "persona file" in message
        assert marker not in message

    def test_canary_in_an_unknown_field(self, engine):
        marker = canary.generate()
        assert "untranslated detail" in refused({"zzz": f"x {marker}"}, engine)

    def test_history_errors_propagate(self, engine):
        class Broken(MemoryHistory):
            def sent(self, scope, text):
                raise VeilError("history unreadable")

        with pytest.raises(VeilError, match="history unreadable"):
            run({"system": "x"}, engine, Broken())

    def test_lone_surrogate_text_does_not_crash(self, engine):
        body = {"messages": [user(text("\ud800 Jane"))]}
        assert run(body, engine).body["messages"][0]["content"][0]["text"] == "\ud800 Alex"


# ── property: nothing real survives outside the exempt places ─────────────────

PLANTED = [
    "Jane Doe",
    "janed",
    "jane.doe@xyz.example.test",
    "Doe",
    "asthma",
    "/home/janed/x",
    "XYZIT",
]
EXEMPT = "EXEMPT"  # in a place the proxy must leave alone, with a real form beside it

planted_text = st.sampled_from(PLANTED).map(lambda real: f"a {real} b")
plain = st.one_of(st.text(alphabet="abcdef xyz.-_/:0123", max_size=12), planted_text)
safe_text = st.text(alphabet="abcdef xyz.-_/:0123", max_size=12)
safe_keys = st.sampled_from(["new_field", "extra", "k", "a b"])
keys = st.one_of(safe_keys, safe_keys, safe_keys, st.sampled_from(PLANTED))
unknown = st.recursive(
    st.one_of(safe_text, safe_text, plain, st.integers(), st.booleans(), st.none()),
    lambda child: st.one_of(st.lists(child, max_size=3), st.dictionaries(keys, child, max_size=3)),
    max_leaves=6,
)
extras = st.dictionaries(keys, unknown, max_size=2)


@st.composite
def blocks(draw, role: str):
    kind = draw(
        st.sampled_from(
            ["text", "tool_result", "document", "image", "unknown", "tool_use", "thinking"]
        )
    )
    extra = draw(extras)
    if role == "assistant":
        if kind == "thinking":
            return {
                "type": "thinking",
                "thinking": f"{EXEMPT} {draw(planted_text)}",
                "signature": f"{EXEMPT}-sig",
                **extra,
            }
        if kind == "tool_use":
            return {
                "type": "tool_use",
                "id": f"{EXEMPT}_id",
                "name": "Read",
                "input": draw(extras),
                **extra,
            }
        if kind == "text":
            return {"type": "text", "text": draw(plain), **extra}
        return {"type": "unknown", **extra}
    if kind == "text":
        return {"type": "text", "text": draw(plain), **extra}
    if kind == "tool_result":
        content = draw(st.one_of(plain, st.lists(blocks("user"), max_size=2)))
        return {
            "type": "tool_result",
            "tool_use_id": f"{EXEMPT}_{draw(planted_text)}",
            "content": content,
            **extra,
        }
    if kind == "document":
        source = draw(
            st.one_of(
                st.just({"type": "text", "media_type": "text/plain", "data": draw(plain)}),
                st.just(
                    {"type": "base64", "media_type": "application/pdf", "data": f"{EXEMPT}Jane"}
                ),
            )
        )
        return {"type": "document", "title": draw(plain), "source": source, **extra}
    if kind == "image":
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": f"{EXEMPT}Jane"},
            **extra,
        }
    return {"type": "unknown", **extra}


@st.composite
def requests_(draw):
    body = dict(draw(extras))
    body["model"] = "claude-sonnet-5-6"
    if draw(st.booleans()):
        body["system"] = draw(st.one_of(plain, st.lists(blocks("user"), max_size=2)))
    messages = []
    for role in draw(st.lists(st.sampled_from(["user", "assistant", "system"]), max_size=4)):
        content = draw(st.one_of(plain, st.lists(blocks(role), max_size=3)))
        messages.append({"role": role, "content": content, **draw(extras)})
    body["messages"] = messages
    if draw(st.booleans()):
        schema = {
            "type": "object",
            "properties": draw(st.dictionaries(keys, unknown, max_size=2)),
            **draw(extras),
        }
        body["tools"] = [
            {"name": "t", "description": draw(plain), "input_schema": schema, **draw(extras)}
        ]
    if draw(st.booleans()):
        body["metadata"] = {"user_id": f"{EXEMPT}_user_Jane", **draw(extras)}
    return body  # fmt: skip


def outside_exempt(value):
    """Every string and key that is not in an exempt place (marked EXEMPT by the generator)."""
    if isinstance(value, str):
        if EXEMPT not in value:
            yield value
    elif isinstance(value, dict):
        if value.get("type") in ("thinking", "redacted_thinking"):
            return
        for key, item in value.items():
            yield key
            yield from outside_exempt(item)
    elif isinstance(value, list):
        for item in value:
            yield from outside_exempt(item)


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(requests_())
def test_no_real_form_survives_outside_exempt_places(body):
    engine = ENGINE
    before = copy.deepcopy(body)
    try:
        out = translate_request(body, engine, MemoryHistory(), SCOPE).body
    except Refused:
        return  # refusing is always allowed
    assert body == before
    for item in outside_exempt(out):
        for real in PLANTED:
            assert f"a {real} b" not in item, (real, item)
            assert item != real, (real, item)
        assert not engine.sensitive(item)
    for exempt in outside_exempt_marked(body):
        assert exempt in dump(out)


def outside_exempt_marked(value):
    """The EXEMPT strings of the input: each must reach the output untouched."""
    if isinstance(value, str):
        if EXEMPT in value:
            yield json.dumps(value)[1:-1]
    elif isinstance(value, dict):
        for item in value.values():
            yield from outside_exempt_marked(item)
    elif isinstance(value, list):
        for item in value:
            yield from outside_exempt_marked(item)


safe_unknown = st.recursive(
    st.one_of(safe_text, st.integers(), st.booleans(), st.none()),
    lambda child: st.one_of(
        st.lists(child, max_size=3), st.dictionaries(safe_keys, child, max_size=3)
    ),
    max_leaves=6,
)


@settings(max_examples=100, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(safe_unknown, safe_unknown, safe_unknown)
def test_unknown_fields_without_real_forms_pass_through_untouched(a, b, c):
    body = {
        "model": "m",
        "zzz": a,
        "messages": [
            {"role": "user", "content": [{"type": "mystery", "v": b}], "extra": c},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t", "name": "n", "input": a}],
            },
        ],
        "tools": [{"name": "t", "input_schema": {"type": "object", "x-extra": b}}],
    }
    assert translate_request(body, ENGINE, MemoryHistory(), SCOPE).body == body
