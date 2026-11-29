"""
llm.py - The one place the API connects LangFlow.

Each call is an HTTP POST to {OPENAI_BASE_URL}/chat/completions, so the same code
works with vLLM, Gemini's OpenAI-compatible endpoint, OpenAI, or SGLang.
"""
import json
import logging
from typing import AsyncIterator

import httpx

from . import config

log = logging.getLogger("minerva.llm")

def _to_input(messages: list[dict]) -> str:
    """Flatten a chat into one text input."""
    *earlier, last = messages
    parts = [m["content"] for m in earlier if m["role"] == "system"]
    history = [f"{m['role'].capitalize()}: {m['content']}" for m in earlier if m["role"] != "system"]
    if history:
        parts.append("Conversation so far:\n" + "\n".join(history))
    parts.append(last["content"])
    return "\n\n".join(parts)

def _request(flow: str, messages: list[dict], session_id: str, stream: bool) -> dict:
    return {
        "url": f"{config.LANGFLOW_URL}/api/v1/run/{flow}" + ("?stream=true" if stream else ""),
        "json": {"input_value": _to_input(messages), "input_type": "chat",
                 "output_type": "chat", "session_id": session_id},
        "headers": {"x-api-key": config.LANGFLOW_API_KEY},
    }

def _message_text(result: dict) -> str:
    """The answer lives at outputs[0].outputs[0].results.message.text."""
    try:
        return result["outputs"][0]["outputs"][0]["results"]["message"]["text"] or ""
    except (KeyError, IndexError, TypeError):
        return ""
    
async def stream(flow: str, messages: list[dict], session_id: str) -> AsyncIterator[str]:
    """Run a flow and yield the answer piece by piece."""
    got_tokens = False
    async with httpx.AsyncClient(timeout=config.REQUEST_TIMOUT_SECONDS) as client:
        async with client.stream("POST", **_request(flow, messages, session_id, True)) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line.strip():
                    continue
                event = json.loads(line)
                kind, data = event.get("event"), event.get("data") or {}
                if kind == "token" and data.get("chunk"):
                    got_tokens = True
                    yield data["chunk"]
                elif kind == "error":
                    log.error("Flow %s failed: %s", flow, data)
                    raise RuntimeError("Langflow flow error")
                elif kind == "end":
                    if not got_tokens:  # the flow's model isn't streaming
                        yield _message_text(data.get("result") or {})
                    return


async def complete(flow: str, messages: list[dict], session_id: str) -> str:
    """Run a flow and return the whole answer at once."""
    async with httpx.AsyncClient(timeout=config.REQUEST_TIMOUT_SECONDS) as client:
        resp = await client.post(**_request(flow, messages, session_id, False))
        resp.raise_for_status()
        return _message_text(resp.json())

def custom_error(err: Exception) -> str:
    """Turn a Langflow problem into a user friendly message"""
    if isinstance(err, httpx.TimeoutException):
        return "The AI service took too long to respond. Please try again."
    if isinstance(err, httpx.HTTPStatusError):
        code = err.response.status_code
        if code in (401, 403):
            return "Langflow rejected the API key. Check LANGFLOW_API_KEY in api/.env."
        if code == 404:
            return "The agent's flow wasn't found. Check the flow names in api/.env."
        return f"The AI service returned an error ({code})."
    if isinstance(err, httpx.RequestError):
        return "Can't reach the AI service right now. Please try again shortly."
    return "The AI service failed unexpectedly. Please try again."