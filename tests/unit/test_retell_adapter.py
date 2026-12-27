"""The Retell adapter against a fake Retell API. No network and no key."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from email.message import Message
from typing import Any

import pytest

from tests.helpers import NOW, FakeLLM, make_scenario
from voice_agent_evals.adapters.base import CALL_CONNECTED, AgentError, SessionContext
from voice_agent_evals.adapters.retell import (
    RetellChatAdapter,
    RetellClient,
    RetellSession,
    to_turn,
)
from voice_agent_evals.backend import MockBackend
from voice_agent_evals.business import BusinessProfile
from voice_agent_evals.scenarios import Fixtures


def says(text: str) -> dict[str, Any]:
    return {"role": "agent", "content": text}


def invokes(name: str, arguments: Any = "{}", tool_id: str = "t1", **extra: Any) -> dict[str, Any]:
    call = {"role": "tool_call_invocation", "tool_call_id": tool_id, "name": name}
    return {**call, "arguments": arguments, **extra}


def result(content: Any, *, ok: bool | None = True, tool_id: str = "t1") -> dict[str, Any]:
    message = {"role": "tool_call_result", "tool_call_id": tool_id, "content": content}
    return message if ok is None else {**message, "successful": ok}


class FakeRetell:
    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.sent: list[tuple[str, str, dict[str, Any] | None]] = []

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        self.sent.append((method, path, body))
        return self.answers.pop(0)


def start(dental: BusinessProfile, api: FakeRetell) -> RetellSession:
    backend = MockBackend(dental, NOW, Fixtures())
    ctx = SessionContext(make_scenario(), dental, backend, FakeLLM())
    return RetellChatAdapter("retell-v1", "agent_abc", api).start_session(ctx)


class TestSession:
    def test_chat_opens_with_the_business_facts_and_call_time(
        self, dental: BusinessProfile
    ) -> None:
        api = FakeRetell({"chat_id": "c1"})
        start(dental, api)
        method, path, body = api.sent[0]
        assert (method, path) == ("POST", "/create-chat") and body is not None
        assert body["agent_id"] == "agent_abc"
        variables = body["retell_llm_dynamic_variables"]
        assert variables["business_name"] == dental.name
        assert "Thursday 29 October 2026, 10:15" in variables["now"]
        assert all(isinstance(v, str) for v in variables.values()), "Retell takes strings only"

    def test_agent_is_asked_to_speak_first_then_hears_the_caller(
        self, dental: BusinessProfile
    ) -> None:
        api = FakeRetell(
            {"chat_id": "c1"}, {"messages": [says("Hi!")]}, {"messages": [says("Sure.")]}
        )
        session = start(dental, api)
        assert session.greet().text == "Hi!"
        assert session.reply("A cleaning please").text == "Sure."
        bodies = [body or {} for _, path, body in api.sent if path == "/create-chat-completion"]
        assert [b["content"] for b in bodies] == [CALL_CONNECTED, "A cleaning please"]
        assert {b["chat_id"] for b in bodies} == {"c1"}
        assert bodies[0]["idempotency_key"] != bodies[1]["idempotency_key"]

    def test_a_begin_message_is_the_greeting(self, dental: BusinessProfile) -> None:
        api = FakeRetell({"chat_id": "c1", "message_with_tool_calls": [says("Welcome!")]})
        assert start(dental, api).greet().text == "Welcome!"
        assert len(api.sent) == 1, "nothing is sent to an agent that has already spoken"

    def test_a_chat_is_ended_once_when_the_caller_hangs_up(self, dental: BusinessProfile) -> None:
        api = FakeRetell({"chat_id": "c1"}, {"messages": [says("Hi!")]}, None)
        session = start(dental, api)
        session.greet()
        session.close()
        session.close()
        assert [s[:2] for s in api.sent[2:]] == [("PATCH", "/end-chat/c1")]

    def test_a_chat_the_agent_ended_is_left_alone(self, dental: BusinessProfile) -> None:
        api = FakeRetell({"chat_id": "c1"}, {"messages": [says("Bye."), invokes("end_call")]})
        session = start(dental, api)
        assert session.reply("Bye").ended_call
        session.close()
        assert len(api.sent) == 2

    def test_a_chat_that_cannot_be_ended_does_not_fail_the_scenario(
        self, dental: BusinessProfile
    ) -> None:
        class Down(FakeRetell):
            def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
                if method == "PATCH":
                    raise AgentError("down")
                return super().request(method, path, body)

        start(dental, Down({"chat_id": "c1"})).close()

    @pytest.mark.parametrize("answer", [None, {}, {"chat_id": ""}])
    def test_no_chat_is_an_agent_error(self, dental: BusinessProfile, answer: Any) -> None:
        with pytest.raises(AgentError, match="did not open a chat"):
            start(dental, FakeRetell(answer))

    def test_an_answer_without_messages_is_an_agent_error(self, dental: BusinessProfile) -> None:
        with pytest.raises(AgentError, match="without a list of messages"):
            start(dental, FakeRetell({"chat_id": "c1"}, {"status": "error"})).reply("Hello")


class TestToTurn:
    def test_tool_call_and_result_are_matched_by_id(self) -> None:
        turn = to_turn(
            [
                says("Let me check."),
                invokes("check_availability", '{"date": "2026-10-30"}', "a"),
                invokes("find_booking", {"phone": "x"}, "b"),
                result({"found": False}, tool_id="b"),
                result('{"free": ["09:00"]}', tool_id="a"),
                says("Nine is free."),
            ]
        )
        assert turn.text == "Let me check. Nine is free."
        assert [(c.name, c.arguments, c.result) for c in turn.tool_calls] == [
            ("check_availability", {"date": "2026-10-30"}, {"free": ["09:00"]}),
            ("find_booking", {"phone": "x"}, {"found": False}),
        ]
        assert not turn.ended_call

    @pytest.mark.parametrize("content", ["timeout", '{"detail": "timeout"}', "", None])
    def test_a_failed_tool_call_reads_as_failed(self, content: Any) -> None:
        turn = to_turn([invokes("create_booking"), result(content, ok=False)])
        assert not turn.tool_calls[0].ok

    def test_the_backends_own_error_code_is_kept(self) -> None:
        turn = to_turn([invokes("create_booking"), result({"error": "slot_taken"}, ok=False)])
        assert turn.tool_calls[0].result == {"error": "slot_taken"}

    def test_a_plain_text_or_list_result_is_kept(self) -> None:
        for content, kept in [("booked", "booked"), ("[1, 2]", [1, 2])]:
            turn = to_turn([invokes("create_booking"), result(content, ok=None)])
            assert turn.tool_calls[0].ok and turn.tool_calls[0].result == {"content": kept}

    @pytest.mark.parametrize(
        "message", [invokes("end_call"), invokes("hang_up", tool_type="end_call")]
    )
    def test_end_call_ends_the_call_whatever_it_is_named(self, message: dict[str, Any]) -> None:
        turn = to_turn([says("Bye."), message])
        assert turn.ended_call
        assert turn.tool_calls[0].name == "end_call", "the transcript orders calls by this name"

    def test_other_roles_are_ignored(self) -> None:
        turn = to_turn([{"role": "node_transition"}, says("Hi")])
        assert turn.text == "Hi" and turn.tool_calls == ()


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.com", code, "no", Message(), io.BytesIO())


class TestClient:
    def client(
        self, monkeypatch: pytest.MonkeyPatch, *answers: bytes | Exception
    ) -> tuple[RetellClient, list[urllib.request.Request], list[float]]:
        queue = list(answers)
        sent: list[urllib.request.Request] = []
        slept: list[float] = []

        def urlopen(request: urllib.request.Request, timeout: float) -> io.BytesIO:
            sent.append(request)
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer)

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        return RetellClient("test-key", max_retries=2, sleep=slept.append), sent, slept

    def test_request_shape(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, sent, _ = self.client(monkeypatch, b'{"chat_id": "c1"}')
        assert client.request("POST", "/create-chat", {"agent_id": "a"}) == {"chat_id": "c1"}
        assert sent[0].full_url == "https://api.retellai.com/create-chat"
        assert sent[0].get_header("Authorization") == "Bearer test-key"
        assert isinstance(sent[0].data, bytes) and json.loads(sent[0].data) == {"agent_id": "a"}

    def test_an_empty_answer_is_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, _, _ = self.client(monkeypatch, b"")
        assert client.request("PATCH", "/end-chat/c1") is None

    @pytest.mark.parametrize("problem", [http_error(429), http_error(503), OSError("reset")])
    def test_a_message_is_sent_again_with_the_same_key(
        self, monkeypatch: pytest.MonkeyPatch, problem: Exception
    ) -> None:
        client, sent, slept = self.client(monkeypatch, problem, problem, b'{"messages": []}')
        client.request("POST", "/create-chat-completion", {"idempotency_key": "k"})
        assert len({r.data for r in sent}) == 1 and len(sent) == 3
        assert slept == [1.0, 2.0]

    @pytest.mark.parametrize("problem", [http_error(500), OSError("reset")])
    def test_a_chat_that_may_exist_is_not_opened_twice(
        self, monkeypatch: pytest.MonkeyPatch, problem: Exception
    ) -> None:
        client, sent, _ = self.client(monkeypatch, problem)
        with pytest.raises(AgentError):
            client.request("POST", "/create-chat", {"agent_id": "a"})
        assert len(sent) == 1

    def test_a_refused_key_is_not_retried_or_printed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, sent, _ = self.client(monkeypatch, http_error(401))
        with pytest.raises(AgentError, match="HTTP 401") as caught:
            client.request("POST", "/create-chat-completion", {"idempotency_key": "k"})
        assert len(sent) == 1 and "test-key" not in str(caught.value)

    def test_it_gives_up_after_the_last_retry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client, sent, _ = self.client(monkeypatch, *[http_error(429)] * 3)
        with pytest.raises(AgentError, match="HTTP 429"):
            client.request("POST", "/create-chat", {"agent_id": "a"})
        assert len(sent) == 3

    def test_a_missing_key_says_which_variable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("RETELL_API_KEY", raising=False)
        with pytest.raises(AgentError, match="RETELL_API_KEY"):
            RetellClient()
