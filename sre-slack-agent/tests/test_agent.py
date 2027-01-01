import asyncio
import copy
import json
from unittest.mock import AsyncMock, patch

import pytest

from agent.agent import _format_incident_update, _trim_history, run_agent
from agent.conversation_store import ConversationStore


class FakeResponse:
    def __init__(self, payload, status=200):
        self.status = status
        self._body = json.dumps(payload)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self):
        return self._body


class FakeClientSession:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, url, json):
        self.requests.append((url, copy.deepcopy(json)))
        return FakeResponse(next(self.responses))


class BlockingResponse:
    def __init__(self, started, cancelled):
        self.started = started
        self.cancelled = cancelled

    async def __aenter__(self):
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise

    async def __aexit__(self, *args):
        return False


class BlockingClientSession:
    def __init__(self, started, cancelled):
        self.started = started
        self.cancelled = cancelled

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def post(self, url, json):
        return BlockingResponse(self.started, self.cancelled)


def response(content, tool_calls=None, thinking=None):
    message = {"role": "assistant", "content": content}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    if thinking is not None:
        message["thinking"] = thinking
    return {"message": message}


def response_with_done_reason(content, done_reason):
    return {
        "message": {"role": "assistant", "content": content},
        "done_reason": done_reason,
    }


class TestRunAgent:
    @pytest.mark.asyncio
    async def test_skips_the_run_when_already_stopped(self):
        stopped = asyncio.Event()
        stopped.set()

        with patch("agent.agent.aiohttp.ClientSession") as client_session:
            result = await run_agent("hello", session_id="S1", stopped=stopped)

        assert result == ("", "S1")
        client_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_formats_complete_incident_fields_without_model_paraphrasing(
        self, monkeypatch
    ):
        store = ConversationStore()
        monkeypatch.setattr("agent.agent.conversation_store", store)
        prompt = (
            "Draft a concise incident update. Checkout errors are elevated; "
            "root cause is unknown. Impact: TBD. Current action: investigation "
            "underway. Next update: TBD. Don't ask follow-up questions."
        )

        with patch("agent.agent.aiohttp.ClientSession") as client_session:
            result, session_id = await run_agent(prompt)

        assert result == (
            "Incident Update\n"
            "Summary: Checkout errors are elevated; root cause is unknown\n"
            "Impact: TBD\n"
            "Current action: investigation underway\n"
            "Next update: TBD"
        )
        client_session.assert_not_called()
        assert store.get(session_id)[-1] == {
            "role": "assistant",
            "content": result,
        }

    @pytest.mark.asyncio
    async def test_formats_field_only_input_without_inventing_a_summary(
        self, monkeypatch
    ):
        monkeypatch.setattr("agent.agent.conversation_store", ConversationStore())
        prompt = (
            "Impact: TBD | Current action: Investigation underway | Next update: TBD."
        )

        with patch("agent.agent.aiohttp.ClientSession") as client_session:
            result, _ = await run_agent(prompt)

        assert result == (
            "Incident Update\n"
            "Summary: TBD\n"
            "Impact: TBD\n"
            "Current action: Investigation underway\n"
            "Next update: TBD"
        )
        client_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_uses_model_when_structured_incident_fields_are_incomplete(
        self, monkeypatch
    ):
        client = FakeClientSession([response("What was the impact?")])
        monkeypatch.setattr("agent.agent.conversation_store", ConversationStore())
        monkeypatch.setattr("agent.agent.aiohttp.ClientSession", lambda timeout: client)

        result, _ = await run_agent(
            "Draft an update. Current action: investigating. Next update: TBD."
        )

        assert result == "What was the impact?"
        assert len(client.requests) == 1

    @pytest.mark.asyncio
    async def test_sends_messages_to_ollama_and_resumes_local_history(
        self, monkeypatch
    ):
        client = FakeClientSession([response("Hello"), response("How can I help?")])
        monkeypatch.setattr("agent.agent.conversation_store", ConversationStore())
        monkeypatch.setattr("agent.agent.aiohttp.ClientSession", lambda timeout: client)

        first_response, session_id = await run_agent("Hi")
        second_response, resumed_session_id = await run_agent(
            "What next?", session_id=session_id
        )

        assert first_response == "Hello"
        assert second_response == "How can I help?"
        assert resumed_session_id == session_id
        first_messages = client.requests[0][1]["messages"]
        second_messages = client.requests[1][1]["messages"]
        assert first_messages[0]["role"] == "system"
        assert second_messages[-3:] == [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello"},
            {"role": "user", "content": "What next?"},
        ]

    @pytest.mark.asyncio
    async def test_executes_only_the_supported_emoji_tool(self, monkeypatch):
        client = FakeClientSession(
            [
                response(
                    "",
                    [
                        {
                            "function": {
                                "name": "add_emoji_reaction",
                                "arguments": {"emoji_name": "books"},
                            }
                        }
                    ],
                    thinking="internal model reasoning",
                ),
                response("I can help with that."),
            ]
        )
        reaction = AsyncMock(return_value="Reacted with :books:")
        monkeypatch.setattr("agent.agent.conversation_store", ConversationStore())
        monkeypatch.setattr("agent.agent.aiohttp.ClientSession", lambda timeout: client)
        monkeypatch.setattr("agent.agent.add_emoji_reaction_tool", reaction)

        result, _ = await run_agent("I am studying")

        assert result == "I can help with that."
        reaction.assert_awaited_once_with({"emoji_name": "books"}, None)
        assert client.requests[1][1]["messages"][-2]["thinking"] == (
            "internal model reasoning"
        )
        assert client.requests[1][1]["messages"][-1] == {
            "role": "tool",
            "tool_name": "add_emoji_reaction",
            "content": "Reacted with :books:",
        }

    @pytest.mark.asyncio
    async def test_surfaces_ollama_http_errors(self, monkeypatch):
        client = FakeClientSession([])

        class ErrorClientSession(FakeClientSession):
            def post(self, url, json):
                return FakeResponse({"error": "model not found"}, status=404)

        client = ErrorClientSession([])
        monkeypatch.setattr("agent.agent.aiohttp.ClientSession", lambda timeout: client)

        with pytest.raises(RuntimeError, match="Ollama returned HTTP 404"):
            await run_agent("hello")

    @pytest.mark.asyncio
    async def test_surfaces_truncated_ollama_responses(self, monkeypatch):
        client = FakeClientSession([response_with_done_reason("partial", "length")])
        monkeypatch.setattr("agent.agent.aiohttp.ClientSession", lambda timeout: client)

        with pytest.raises(RuntimeError, match="token limit before completing"):
            await run_agent("hello")

    @pytest.mark.asyncio
    async def test_stop_cancels_the_in_flight_ollama_request(self, monkeypatch):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        client = BlockingClientSession(started, cancelled)
        stopped = asyncio.Event()
        monkeypatch.setattr("agent.agent.aiohttp.ClientSession", lambda timeout: client)

        request = asyncio.create_task(run_agent("hello", stopped=stopped))
        await started.wait()
        stopped.set()
        result = await request

        assert result == ("", None)
        assert cancelled.is_set()


def test_trims_old_turns_but_preserves_the_system_prompt():
    messages = [{"role": "system", "content": "system"}]
    for turn in range(10):
        messages.extend(
            [
                {"role": "user", "content": f"user-{turn}"},
                {"role": "assistant", "content": f"assistant-{turn}"},
            ]
        )

    result = _trim_history(messages)

    assert result[0] == messages[0]
    assert result[1]["content"] == "user-2"
    assert len([message for message in result if message["role"] == "user"]) == 8


def test_does_not_append_instruction_with_curly_apostrophe_to_next_update():
    result = _format_incident_update(
        "Impact: TBD | Current action: investigation underway | "
        "Next update: TBD. Don\u2019t ask follow-up questions."
    )

    assert result == (
        "Incident Update\n"
        "Summary: TBD\n"
        "Impact: TBD\n"
        "Current action: investigation underway\n"
        "Next update: TBD"
    )


def test_keeps_negations_and_requests_that_are_part_of_field_values():
    result = _format_incident_update(
        "Impact: customers do not see their orders. "
        "Current action: rolling back, please hold deploys. Do not restart pods. "
        "Next update: 15:00. Please do not page the database team."
    )

    assert result == (
        "Incident Update\n"
        "Summary: TBD\n"
        "Impact: customers do not see their orders\n"
        "Current action: rolling back, please hold deploys. Do not restart pods\n"
        "Next update: 15:00. Please do not page the database team"
    )
