import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, cast

from pydantic import BaseModel, ValidationError

from app.ai.catalog import ALL_TOOLS
from app.ai.llm.base import ToolCall, ToolSpec
from app.ai.llm.schema import wire_schema
from app.ai.session import AssistantAuthorizationError, Session
from app.conversation.state import ConversationState
from app.knowledge.digest import ClinicKnowledge

# The directory lists at most this many of each; a longer list is cut, so still a lookup.
from app.voice.keyterms import MAX_LISTED


def listed_in_prompt(directory: dict[str, Any] | None) -> frozenset[str]:
    """The lookups the prompt answers already: the doctors and services it lists with their
    ids, when the lists are whole. With several locations each doctor's is listed too."""
    if not directory:
        return frozenset()
    doctors = cast(list[Any], directory.get("doctors") or [])
    services = cast(list[Any], directory.get("services") or [])
    tools: set[str] = set()
    if services and len(services) < MAX_LISTED:
        tools.add("list_services")
    located = not directory.get("locations") or all(
        isinstance(doctor, dict) and cast(dict[str, Any], doctor).get("location")
        for doctor in doctors
    )
    if doctors and len(doctors) < MAX_LISTED and located:
        tools.add("list_providers")
    return frozenset(tools)


class ToolValidationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    schema: type[BaseModel]
    handler: Callable[[Session, ConversationState, BaseModel], Awaitable[BaseModel]]


@lru_cache(maxsize=64)
def _parameters(schema: type[BaseModel]) -> dict[str, Any]:
    # Only static schema classes are cached, never tenant data or bound handlers.
    return wire_schema(schema.model_json_schema())


class ToolRegistry:
    def __init__(self, tools: list[Tool], timeout_seconds: float = 5) -> None:
        if len({tool.name for tool in tools}) != len(tools):
            raise ValueError("Duplicate tool registration")
        if any(tool.name not in ALL_TOOLS for tool in tools):
            raise ValueError("Only registered frontdesk capabilities may be exposed")
        self._tools = {tool.name: tool for tool in tools}
        self.timeout_seconds = timeout_seconds

    def specs(self, session: Session) -> tuple[ToolSpec, ...]:
        listed = listed_in_prompt(session.directory)
        knowledge = session.knowledge
        if isinstance(knowledge, ClinicKnowledge) and not knowledge.searched:
            # The documents are all in the instructions already, or there are none.
            listed |= {"get_knowledge"}
        return tuple(
            ToolSpec(tool.name, tool.description, _parameters(tool.schema))
            for tool in self._tools.values()
            if tool.name in session.available_tools and tool.name not in listed
        )

    def validate(
        self, session: Session, state: ConversationState, call: ToolCall
    ) -> tuple[Tool, BaseModel]:
        session.validate(state)
        tool = self._tools.get(call.name)
        if tool is None or call.name not in session.available_tools:
            raise AssistantAuthorizationError("Tool is not permitted")
        if call.arguments is None:
            raise ToolValidationError("Tool arguments are invalid")
        try:
            # Strict: no extra fields and no coercion of what the model wrote.
            return tool, tool.schema.model_validate_json(json.dumps(call.arguments), strict=True)
        except (ValueError, ValidationError, RecursionError):
            raise ToolValidationError("Tool arguments are invalid") from None

    async def execute(
        self, session: Session, state: ConversationState, call: ToolCall
    ) -> dict[str, Any]:
        tool, payload = self.validate(session, state, call)
        async with asyncio.timeout(self.timeout_seconds):
            result = await tool.handler(session, state, payload)
        if len(result.model_dump_json()) > 16384:
            raise ToolValidationError("Tool result exceeds limit")
        return result.model_dump(mode="json")
