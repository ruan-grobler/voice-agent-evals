"""Drive a deployed Retell chat agent: test the agent itself, not a copy of its prompt.

Retell runs the prompt, the model and the tools. This adapter only passes the
caller's words on and turns Retell's messages into an `AgentTurn`. The agent's
custom functions run wherever they point, so point them at a test backend and
never at a live booking system.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from typing import Any, Protocol

from voice_agent_evals.adapters.base import (
    CALL_CONNECTED,
    AgentError,
    AgentTurn,
    SessionContext,
)
from voice_agent_evals.prompts import prompt_values
from voice_agent_evals.transcript import ToolCall

RETELL_URL = "https://api.retellai.com"
END_CALL = "end_call"
RETRY_STATUS = {429, 500, 502, 503, 504}


class RetellAPI(Protocol):
    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any: ...


class RetellClient:
    """A small client for the three chat endpoints the adapter needs."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        max_retries: int = 3,
        timeout_s: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        key = api_key or os.environ.get("RETELL_API_KEY")
        if not key:
            raise AgentError("a Retell agent needs a key: export RETELL_API_KEY first")
        self._key = key
        self._max_retries = max_retries
        self._timeout_s = timeout_s
        self._sleep = sleep

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """Send one request. Only a request that is safe to send twice is tried again."""
        # A chat message carries an idempotency key. Ending a chat twice does no harm. A second
        # create-chat could leave a stray chat open, so only a refusal (429) is retried there.
        repeatable = method == "PATCH" or "idempotency_key" in (body or {})
        for attempt in range(self._max_retries + 1):
            last = attempt == self._max_retries
            request = urllib.request.Request(
                f"{RETELL_URL}{path}",
                method=method,
                data=None if body is None else json.dumps(body).encode(),
                headers={
                    "Authorization": f"Bearer {self._key}",
                    "Content-Type": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(request, timeout=self._timeout_s) as response:
                    raw = response.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as exc:
                may_retry = exc.code == 429 or (repeatable and exc.code in RETRY_STATUS)
                if last or not may_retry:
                    raise AgentError(f"Retell answered HTTP {exc.code} to {method} {path}") from exc
            except (OSError, json.JSONDecodeError) as exc:
                if last or not repeatable:
                    raise AgentError(f"Retell could not be reached for {method} {path}") from exc
            self._sleep(2.0**attempt)
        raise AssertionError("unreachable")  # pragma: no cover


def _parsed(value: Any) -> dict[str, Any]:
    """Retell sends tool arguments and results as an object or as a JSON string."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {"content": value} if value else {}
    if isinstance(value, dict):
        return value
    return {} if value is None else {"content": value}


def to_turn(messages: list[dict[str, Any]]) -> AgentTurn:
    """Turn the new messages of one chat completion into one agent turn."""
    spoken: list[str] = []
    invoked: dict[str, dict[str, Any]] = {}
    results: dict[str, dict[str, Any]] = {}
    for message in messages:
        role = message.get("role")
        if role == "agent":
            spoken.append(str(message.get("content") or "").strip())
        elif role == "tool_call_invocation":
            invoked[str(message.get("tool_call_id") or f"call_{len(invoked) + 1}")] = message
        elif role == "tool_call_result":
            result = _parsed(message.get("content"))
            if message.get("successful") is False and "error" not in result:
                # The checks read a result with an `error` key as a failed call.
                result = {"error": "tool_failed", **result}
            results[str(message.get("tool_call_id"))] = result
    calls: list[ToolCall] = []
    ended = False
    for call_id, message in invoked.items():
        is_end = END_CALL in (message.get("tool_type"), message.get("name"))
        ended = ended or is_end
        name = END_CALL if is_end else str(message.get("name"))
        # An end call or a transfer may have no result. That is not a failure.
        calls.append(
            ToolCall(call_id, name, _parsed(message.get("arguments")), results.get(call_id, {}))
        )
    return AgentTurn(" ".join(s for s in spoken if s), tuple(calls), ended)


class RetellSession:
    def __init__(self, api: RetellAPI, chat: dict[str, Any]) -> None:
        self.api = api
        self.chat_id = str(chat["chat_id"])
        self._ended = False
        self._opening = list(chat.get("message_with_tool_calls") or [])

    def greet(self) -> AgentTurn:
        # An agent with a begin message has spoken by the time the chat exists.
        opening = to_turn(self._opening)
        return opening if opening.text else self._send(CALL_CONNECTED)

    def reply(self, caller_text: str) -> AgentTurn:
        return self._send(caller_text)

    def close(self) -> None:
        # Retell keeps a chat open until it is ended. Failing to end one does not change the result.
        if not self._ended:
            self._ended = True
            with contextlib.suppress(AgentError):
                self.api.request("PATCH", f"/end-chat/{self.chat_id}")

    def _send(self, text: str) -> AgentTurn:
        body = {"chat_id": self.chat_id, "content": text, "idempotency_key": uuid.uuid4().hex}
        answer = self.api.request("POST", "/create-chat-completion", body)
        if not isinstance(answer, dict) or not isinstance(answer.get("messages"), list):
            raise AgentError("Retell answered a chat message without a list of messages")
        turn = to_turn(answer["messages"])
        self._ended = self._ended or turn.ended_call
        return turn


class RetellChatAdapter:
    """Opens one Retell chat per scenario, with the scenario's business facts and call time."""

    def __init__(self, agent_id: str, retell_agent_id: str, api: RetellAPI | None = None) -> None:
        self.agent_id = agent_id
        self.retell_agent_id = retell_agent_id
        self._api = api

    def start_session(self, ctx: SessionContext) -> RetellSession:
        if self._api is None:
            self._api = RetellClient()
        body = {
            "agent_id": self.retell_agent_id,
            "retell_llm_dynamic_variables": prompt_values(ctx.business, ctx.scenario.now),
            "metadata": {"source": "voice-agent-evals", "scenario": ctx.scenario.id},
        }
        chat = self._api.request("POST", "/create-chat", body)
        if not isinstance(chat, dict) or not chat.get("chat_id"):
            raise AgentError("Retell did not open a chat")
        return RetellSession(self._api, chat)
