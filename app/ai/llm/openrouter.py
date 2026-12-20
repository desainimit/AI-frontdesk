"""OpenRouter adapter. One request per call; nothing is retried or stored here."""

import hashlib
import hmac
import json
import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import suppress
from typing import Any, cast

import httpx
from pydantic import BaseModel, SecretStr, ValidationError

from app.ai.llm.base import (
    AssistantTurn,
    ChatRequest,
    Completed,
    LLMBlockedError,
    LLMCredentialsError,
    LLMCreditsError,
    LLMInvalidResponseError,
    LLMProviderError,
    LLMRateLimitError,
    LLMRejectedError,
    LLMRequest,
    LLMTimeoutError,
    LLMUnavailableError,
    ModelEvent,
    TextDelta,
    ToolCall,
    ToolResult,
    Usage,
    UsageMeter,
    UserTurn,
)
from app.ai.llm.connections import own_client, shared_client
from app.ai.llm.models import Effort, ModelProfile, profile
from app.ai.llm.schema import wire_schema

logger = logging.getLogger(__name__)

CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
KEY_URL = "https://openrouter.ai/api/v1/key"
DEFAULT_MODEL = "google/gemini-3.8-flash"
CACHED = {"type": "ephemeral"}

# Applied to every request: only endpoints that keep nothing of the conversation (zero
# data retention; these are patients) and that honour every parameter sent, so a model
# never silently ignores the tools or the output schema. The cheapest such endpoint is
# preferred, so a pricier service tier is not picked by default.
ROUTING: dict[str, Any] = {
    "data_collection": "deny",
    "zdr": True,
    "require_parameters": True,
    "sort": "price",
}


def _failure(status: int) -> LLMProviderError:
    if status == 429:
        return LLMRateLimitError("LLM rate limit reached")
    if status == 408:
        return LLMTimeoutError("LLM request timed out")
    if status == 401:
        return LLMCredentialsError("LLM credentials were rejected")
    if status == 402:
        return LLMCreditsError("LLM account has no remaining credit")
    if status >= 500:
        return LLMUnavailableError("LLM is unavailable")
    # 404 included: no endpoint left for this model under the routing above.
    return LLMRejectedError("LLM rejected the request")


def _stream_error(error: object) -> LLMProviderError:
    if isinstance(error, dict):
        code = str(cast(dict[str, Any], error).get("code", ""))
        if code in {"401", "402", "429", "408"}:
            return _failure(int(code))
    return LLMUnavailableError("LLM is unavailable")


def _system(request: ChatRequest, caching: str) -> list[dict[str, Any]]:
    """The fixed instructions, a prefix every turn shares. A model that caches only
    on request is asked to keep them."""
    fixed: dict[str, Any] = {"type": "text", "text": request.system}
    if caching == "explicit":
        fixed["cache_control"] = CACHED
    return [{"role": "system", "content": [fixed]}]


# Keyed with a secret made when the process starts: the marks can be compared within
# one run, never turned back into what was said.
_SHAPE_KEY = secrets.token_bytes(32)


def _mark(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    return hmac.new(_SHAPE_KEY, raw, hashlib.sha256).hexdigest()[:6]


def log_shape(body: dict[str, Any]) -> None:
    """One mark per message and one for the tools, in the order sent, at debug level.

    The provider caches the longest beginning a request shares with an earlier one; on
    the 18 Nov calls only the instructions and tools (~7.6k tokens) were, never the
    conversation before the latest words. Two requests' marks show where they part.
    """
    if not logger.isEnabledFor(logging.DEBUG):
        return
    logger.debug(
        "model_request_shape",
        extra={
            "session": str(body.get("session_id") or "")[:12],
            "tools": _mark(body.get("tools") or []),
            "messages": ",".join(
                f"{message.get('role', '?')[:1]}{_mark(message)}"
                for message in cast(list[dict[str, Any]], body.get("messages") or [])
            ),
        },
    )


def _messages(request: ChatRequest, model: str, caching: str) -> list[dict[str, Any]]:
    messages = _system(request, caching)
    notes_at = request.notes_at
    for index, turn in enumerate(request.turns):
        if index == notes_at and isinstance(turn, UserTurn):
            # The notes and the latest words in one message, the notes first.
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": request.notes},
                        {"type": "text", "text": turn.text},
                    ],
                }
            )
            continue
        if index == notes_at:
            messages.append({"role": "user", "content": request.notes})
        if isinstance(turn, UserTurn):
            messages.append({"role": "user", "content": turn.text})
        elif isinstance(turn, ToolResult):
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": turn.call_id,
                    "content": json.dumps(turn.content, ensure_ascii=False),
                }
            )
        else:
            message: dict[str, Any] = {"role": "assistant", "content": turn.text or None}
            if turn.tool_calls:
                message["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.name,
                            "arguments": json.dumps(call.arguments or {}, ensure_ascii=False),
                        },
                    }
                    for call in turn.tool_calls
                ]
            if turn.provider_state and turn.state_model == model:
                # The model's own reasoning record, which it needs back to go on. A
                # record written by another model (the backup took over) is left out.
                message["reasoning_details"] = turn.provider_state
            messages.append(message)
    if notes_at is not None and notes_at >= len(request.turns):
        messages.append({"role": "user", "content": request.notes})
    return messages


def _usage(counts: dict[str, Any], model: ModelProfile | None) -> Usage:
    details = cast(dict[str, Any], counts.get("prompt_tokens_details") or {})
    input_tokens = int(counts.get("prompt_tokens") or 0)
    output_tokens = int(counts.get("completion_tokens") or 0)
    cached = int(details.get("cached_tokens") or 0)
    reported = counts.get("cost")
    if isinstance(reported, int | float) and not isinstance(reported, bool):
        cost = float(reported)
    else:
        cost = model.cost(input_tokens, output_tokens, cached) if model else 0.0
    return Usage(input_tokens, output_tokens, cached, cost)


class OpenRouterLLMProvider:
    def __init__(
        self,
        api_key: SecretStr,
        model: str,
        timeout_seconds: float,
        max_output_tokens: int,
        *,
        reasoning_effort: Effort | None = "low",
        http_client: httpx.AsyncClient | None = None,
        fastest: bool = False,
        meter: UsageMeter | None = None,
    ) -> None:
        if not api_key.get_secret_value():
            raise LLMCredentialsError("LLM credentials are not configured")
        self._key = api_key
        # The process's pool, kept open between replies; a client given is the caller's.
        shared = None if http_client is not None else shared_client(timeout_seconds)
        self._owns_http = http_client is None and shared is None
        self._http = http_client or shared or own_client(timeout_seconds)
        self.model = model or DEFAULT_MODEL
        self._profile = profile(self.model)
        self._max_output_tokens = max_output_tokens
        self._effort = reasoning_effort
        # On a call the quickest endpoint matters more than the cheapest.
        self._routing = ROUTING | {"sort": "latency"} if fastest else ROUTING
        # The provider's priority lane, where the model has one: answered first when it
        # is busy, for a little more per token.
        self._priority = fastest and self._profile is not None and self._profile.priority_tier
        self._caching = self._profile.caching if self._profile else "implicit"
        self._meter = meter

    def _body(self, session_id: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            # Reasoning is billed as output and counts against this limit.
            "max_tokens": self._max_output_tokens,
            "provider": self._routing,
        }
        if self._effort:
            body["reasoning"] = {"effort": self._effort}
        if self._priority:
            body["service_tier"] = "priority"
        if session_id:
            # Keeps a conversation on the endpoint that holds its cached instructions.
            body["session_id"] = session_id[:256]
        return body

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key.get_secret_value()}"}

    async def stream(self, request: ChatRequest) -> AsyncIterator[ModelEvent]:
        body = self._body(request.session_id) | {
            "messages": _messages(request, self.model, self._caching),
            "stream": True,
            "usage": {"include": True},
        }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.parameters,
                    },
                }
                for tool in request.tools
            ]
        log_shape(body)
        text: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        reasoning: list[Any] = []
        finish: str | None = None
        usage = Usage()
        served_by = ""
        try:
            async with self._http.stream(
                "POST", CHAT_URL, json=body, headers=self._headers()
            ) as response:
                if response.status_code != 200:
                    raise _failure(response.status_code)
                async for line in response.aiter_lines():
                    # Blank lines separate events; lines starting with a colon keep the
                    # connection open while the provider is still working.
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        parsed: object = json.loads(data)
                    except ValueError:
                        raise LLMInvalidResponseError("LLM returned no usable response") from None
                    # A generation failure can arrive inside a 200 response.
                    if not isinstance(parsed, dict):
                        raise LLMInvalidResponseError("Invalid stream event")
                    payload = cast(dict[str, Any], parsed)
                    if "error" in payload:
                        raise _stream_error(payload["error"])
                    served_by = served_by or str(payload.get("provider") or "")[:60]
                    reported = payload.get("usage")
                    if isinstance(reported, dict):
                        usage = _usage(cast(dict[str, Any], reported), self._profile)
                    choices = cast(list[dict[str, Any]], payload.get("choices") or [])
                    if not choices:
                        continue
                    choice = choices[0]
                    if "error" in choice:
                        raise _stream_error(choice["error"])
                    delta = cast(dict[str, Any], choice.get("delta") or {})
                    piece = delta.get("content")
                    if isinstance(piece, str) and piece:
                        text.append(piece)
                        yield TextDelta(piece)
                    for part in cast(list[dict[str, Any]], delta.get("tool_calls") or []):
                        call = calls.setdefault(
                            int(part.get("index") or 0), {"id": "", "name": "", "arguments": ""}
                        )
                        function = cast(dict[str, Any], part.get("function") or {})
                        call["id"] = call["id"] or str(part.get("id") or "")
                        call["name"] = call["name"] or str(function.get("name") or "")
                        call["arguments"] += str(function.get("arguments") or "")
                    reasoning.extend(cast(list[Any], delta.get("reasoning_details") or []))
                    finish = choice.get("finish_reason") or finish
        except httpx.TimeoutException:
            raise LLMTimeoutError("LLM request timed out") from None
        except httpx.HTTPError:
            raise LLMUnavailableError("LLM is unavailable") from None
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            raise LLMInvalidResponseError("Invalid stream event") from None
        if finish == "content_filter":
            raise LLMBlockedError("LLM returned no usable response")
        if finish == "error":
            raise LLMUnavailableError("LLM is unavailable")
        if (calls and finish not in {"tool_calls", "stop"}) or (
            not calls and finish not in {"stop", "length"}
        ):
            raise LLMInvalidResponseError("Incomplete stream")
        tool_calls = tuple(
            ToolCall(call["id"] or f"call_{index}", call["name"], _arguments(call["arguments"]))
            for index, call in sorted(calls.items())
        )
        if not tool_calls and not "".join(text).strip():
            raise LLMInvalidResponseError("LLM returned no usable response")
        yield Completed(
            AssistantTurn("".join(text), tool_calls, reasoning or None, self.model),
            "tool_calls" if tool_calls else "length" if finish == "length" else "stop",
            usage,
            self.model,
            served_by,
        )

    async def generate_structured[T: BaseModel](self, request: LLMRequest, schema: type[T]) -> T:
        instructions = [m.content for m in request.messages if m.role != "user"]
        messages: list[dict[str, str]] = []
        if instructions:
            messages.append({"role": "system", "content": "\n\n".join(instructions)})
        messages.extend(
            {"role": "user", "content": m.content} for m in request.messages if m.role == "user"
        )
        body = self._body() | {
            "messages": messages,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema.__name__,
                    "strict": True,
                    "schema": wire_schema(schema.model_json_schema()),
                },
            },
            "usage": {"include": True},
        }
        if self._effort:
            body["reasoning"] = {"effort": self._effort, "exclude": True}
        try:
            response = await self._http.post(CHAT_URL, json=body, headers=self._headers())
        except httpx.TimeoutException:
            raise LLMTimeoutError("LLM request timed out") from None
        except httpx.HTTPError:
            raise LLMUnavailableError("LLM is unavailable") from None
        if response.status_code != 200:
            raise _failure(response.status_code)
        try:
            payload = cast(dict[str, Any], response.json())
            choices = cast(list[dict[str, Any]], payload.get("choices") or [])
        except ValueError:
            raise LLMInvalidResponseError("LLM returned no complete response") from None
        reported = payload.get("usage")
        if self._meter is not None and isinstance(reported, dict):
            self._meter.add(_usage(cast(dict[str, Any], reported), self._profile))
        if "error" in payload or not choices or "error" in choices[0]:
            raise _stream_error(payload.get("error") or (choices and choices[0].get("error")))
        choice = choices[0]
        finish = choice.get("finish_reason")
        if finish == "content_filter":
            raise LLMBlockedError("LLM returned no usable response")
        if finish == "error":
            raise LLMUnavailableError("LLM is unavailable")
        text = cast(dict[str, Any], choice.get("message") or {}).get("content")
        if finish != "stop" or not isinstance(text, str) or not text:
            raise LLMInvalidResponseError("LLM returned no complete response")
        try:
            return schema.model_validate_json(text)
        except (ValidationError, ValueError):
            raise LLMInvalidResponseError("LLM returned no valid structured response") from None

    async def warm(self) -> None:
        """Open the connection while the call is set up, so the first reply does not
        wait for it. Reads the key's own details: nothing is generated or billed."""
        with suppress(httpx.HTTPError):
            await self._http.get(KEY_URL, headers=self._headers(), timeout=3.0)

    async def close(self) -> None:
        if self._owns_http:
            await self._http.aclose()


def _arguments(raw: str) -> dict[str, Any] | None:
    try:
        parsed: object = json.loads(raw or "{}")
    except ValueError:
        return None
    return cast(dict[str, Any], parsed) if isinstance(parsed, dict) else None
