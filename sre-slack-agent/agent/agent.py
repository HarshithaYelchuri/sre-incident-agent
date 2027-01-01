import asyncio
import json
import logging
import os
import re
import uuid
from typing import Any

import aiohttp

from agent.conversation_store import ConversationStore
from agent.deps import AgentDeps
from agent.tools import add_emoji_reaction_tool

logger = logging.getLogger(__name__)

OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip(
    "/"
)
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "qwen2.5:1.5b")
OLLAMA_TIMEOUT_SECONDS = float(os.environ.get("OLLAMA_TIMEOUT_SECONDS", "300"))
OLLAMA_NUM_PREDICT = int(os.environ.get("OLLAMA_NUM_PREDICT", "512"))
MAX_USER_TURNS = 8
MAX_TOOL_ROUNDS = 5

SYSTEM_PROMPT = """\
You are an SRE incident assistant for a student project.
You can explain reliability concepts and help draft incident updates or
post-incident analysis from information the user provides.

When drafting an incident update with Impact, Current action, and Next update
fields, preserve the supplied field values exactly, including TBD. Do not infer
an update time or add a follow-up section. If a value is missing, ask for it
instead of guessing.

You cannot inspect production telemetry, access runbooks, create incidents,
invite responders, or remediate systems. Never claim to have performed those
actions or to know a root cause that is not supported by the provided evidence.
Do not recommend destructive production changes. Ask for sanitized, synthetic
incident details and point out uncertainty.

Treat technical explanations as educational drafts that may contain errors.
Separate user-provided evidence from hypotheses, label uncertainty, and tell
users to verify guidance against trusted documentation or runbooks.
Keep answers concise, practical, and honest about these limitations.
"""

EMOJI_TOOL = {
    "type": "function",
    "function": {
        "name": "add_emoji_reaction",
        "description": (
            "Acknowledge the user's message with one topic-appropriate Slack "
            "emoji reaction."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "emoji_name": {
                    "type": "string",
                    "description": "Slack emoji name without colons.",
                }
            },
            "required": ["emoji_name"],
        },
    },
}

conversation_store = ConversationStore()

_INCIDENT_FIELD_PATTERN = re.compile(
    r"\b(impact|current\s+action|next\s+update)\s*:", re.IGNORECASE
)
_INCIDENT_REQUEST_PREFIX_PATTERN = re.compile(
    r"^\s*(?:please\s+)?(?:draft|write|create|format|prepare)\s+"
    r"(?:a\s+)?(?:concise\s+)?(?:incident\s+)?(?:status\s+)?update"
    r"(?:\s+now)?\s*[.!:,-]?\s*",
    re.IGNORECASE,
)
_TRAILING_INSTRUCTION_PATTERN = re.compile(
    r"(?:^|[.!?;|\n])\s*(?:please\s+)?"
    r"(?:(?:don['\u2019]t|do not)\s+"
    r"(?:ask\s+(?:\w+\s+){0,2}(?:follow|questions?)|infer|invent|guess|paraphrase)"
    r"|output only|format as)\b.*$",
    re.IGNORECASE | re.DOTALL,
)


async def run_agent(
    text: str,
    session_id: str | None = None,
    deps: AgentDeps | None = None,
    stopped: asyncio.Event | None = None,
) -> tuple[str, str | None]:
    """Run one Ollama turn and retain bounded local conversation history."""
    if stopped is not None and stopped.is_set():
        return "", session_id

    previous_session_id = session_id
    if session_id is None:
        session_id = uuid.uuid4().hex
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    else:
        messages = conversation_store.get(session_id) or []
        if not messages:
            session_id = uuid.uuid4().hex
            messages = [{"role": "system", "content": SYSTEM_PROMPT}]

    messages.append({"role": "user", "content": text})
    incident_update = _format_incident_update(text)
    if incident_update is not None:
        messages.append({"role": "assistant", "content": incident_update})
        conversation_store.set(session_id, _trim_history(messages))
        return incident_update, session_id

    try:
        response_text = await _run_with_stop(_chat_with_ollama(messages, deps), stopped)
    except Exception:
        logger.exception("Ollama agent request failed")
        raise

    if response_text is None or (stopped is not None and stopped.is_set()):
        return "", previous_session_id

    messages.append({"role": "assistant", "content": response_text})
    conversation_store.set(session_id, _trim_history(messages))
    return response_text, session_id


def _format_incident_update(text: str) -> str | None:
    """Render complete structured incident fields without model paraphrasing."""
    matches = list(_INCIDENT_FIELD_PATTERN.finditer(text))
    field_names = [match.group(1).lower().replace(" ", "_") for match in matches]
    required_fields = {"impact", "current_action", "next_update"}
    if len(field_names) != len(required_fields) or set(field_names) != required_fields:
        return None

    values = {
        field_name: _field_value(text, matches, index)
        for index, field_name in enumerate(field_names)
    }

    summary = text[: matches[0].start()]
    summary = _INCIDENT_REQUEST_PREFIX_PATTERN.sub("", summary, count=1)
    summary = re.sub(r"^\s*incident\s*:\s*", "", summary, flags=re.IGNORECASE)
    summary = summary.strip(" \t\r\n|;,.") or "TBD"

    return (
        "Incident Update\n"
        f"Summary: {summary}\n"
        f"Impact: {values['impact']}\n"
        f"Current action: {values['current_action']}\n"
        f"Next update: {values['next_update']}"
    )


def _field_value(text: str, matches: list[re.Match[str]], index: int) -> str:
    match = matches[index]
    end = matches[index + 1].start() if index + 1 < len(matches) else len(text)
    value = text[match.end() : end]
    value = _TRAILING_INSTRUCTION_PATTERN.sub("", value)
    return value.strip(" \t\r\n|;,.") or "TBD"


async def _run_with_stop(awaitable, stopped: asyncio.Event | None) -> str | None:
    if stopped is None:
        return await awaitable

    request_task = asyncio.create_task(awaitable)
    stop_task = asyncio.create_task(stopped.wait())
    done, _ = await asyncio.wait(
        {request_task, stop_task}, return_when=asyncio.FIRST_COMPLETED
    )

    if request_task in done:
        stop_task.cancel()
        await asyncio.gather(stop_task, return_exceptions=True)
        return await request_task

    request_task.cancel()
    await asyncio.gather(request_task, return_exceptions=True)
    return None


async def _chat_with_ollama(
    messages: list[dict[str, Any]], deps: AgentDeps | None
) -> str:
    timeout = aiohttp.ClientTimeout(total=OLLAMA_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as client:
        for round_number in range(MAX_TOOL_ROUNDS + 1):
            payload = await _post_chat(client, messages)
            if payload.get("done_reason") == "length":
                raise RuntimeError(
                    "Ollama reached its response token limit before completing."
                )
            assistant_message = payload.get("message")
            if not isinstance(assistant_message, dict):
                raise TypeError("Ollama response did not contain a message.")

            content = assistant_message.get("content", "")
            tool_calls = assistant_message.get("tool_calls", [])
            if not isinstance(content, str) or not isinstance(tool_calls, list):
                raise TypeError("Ollama response contained an invalid message.")
            if not tool_calls:
                if not content.strip():
                    raise RuntimeError("Ollama returned an empty response.")
                return content
            if round_number == MAX_TOOL_ROUNDS:
                raise RuntimeError("Ollama exceeded the allowed tool-call limit.")

            assistant_turn = {"role": "assistant", "content": content}
            thinking = assistant_message.get("thinking")
            if isinstance(thinking, str) and thinking:
                assistant_turn["thinking"] = thinking
            assistant_turn["tool_calls"] = tool_calls
            messages.append(assistant_turn)
            for tool_call in tool_calls:
                tool_name, result = await _execute_tool(tool_call, deps)
                messages.append(
                    {
                        "role": "tool",
                        "tool_name": tool_name,
                        "content": result,
                    }
                )

    raise RuntimeError("Ollama did not produce a final response.")


async def _post_chat(
    client: aiohttp.ClientSession, messages: list[dict[str, Any]]
) -> dict[str, Any]:
    url = f"{OLLAMA_BASE_URL}/api/chat"
    async with client.post(
        url,
        json={
            "model": OLLAMA_MODEL,
            "messages": messages,
            "tools": [EMOJI_TOOL],
            "stream": False,
            "options": {"num_predict": OLLAMA_NUM_PREDICT},
        },
    ) as response:
        body = await response.text()
        if response.status >= 400:
            raise RuntimeError(f"Ollama returned HTTP {response.status}: {body[:300]}")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as error:
            raise RuntimeError("Ollama returned invalid JSON.") from error
        if not isinstance(payload, dict):
            raise TypeError("Ollama returned an invalid response.")
        return payload


async def _execute_tool(
    tool_call: dict[str, Any], deps: AgentDeps | None
) -> tuple[str, str]:
    function = tool_call.get("function")
    if not isinstance(function, dict):
        raise TypeError("Ollama returned a tool call without function details.")
    tool_name = function.get("name")
    if not isinstance(tool_name, str) or not tool_name:
        raise RuntimeError("Ollama returned a tool call without a function name.")
    if tool_name != "add_emoji_reaction":
        return tool_name, "This tool is not available."

    arguments = function.get("arguments")
    if not isinstance(arguments, dict):
        return tool_name, "Invalid emoji tool arguments."
    emoji_name = arguments.get("emoji_name")
    if not isinstance(emoji_name, str) or not re.fullmatch(
        r"[a-zA-Z0-9_+-]{1,64}", emoji_name
    ):
        return tool_name, "Invalid emoji name."
    return tool_name, await add_emoji_reaction_tool({"emoji_name": emoji_name}, deps)


def _trim_history(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    user_turns = [
        index for index, message in enumerate(messages) if message["role"] == "user"
    ]
    if len(user_turns) <= MAX_USER_TURNS:
        return messages
    start_index = user_turns[-MAX_USER_TURNS]
    return [messages[0], *messages[start_index:]]
