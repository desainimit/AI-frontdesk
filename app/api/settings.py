"""Clinic settings, roles and what the signed-in person may do."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Body, Query, Request, Response
from pydantic import JsonValue

from app.api.tenancy import Context, Cursor, DatabaseDependency, Limit
from app.auth.context import ActorType
from app.auth.policies import Permission, require_permission
from app.core.database.pages import Page, decode_cursor, page
from app.core.database.unit_of_work import UnitOfWork
from app.notifications.service import MessageView, NotificationService, Status, TestMessage
from app.platform.voices import allowed_ids
from app.rbac.catalog import permission_catalog
from app.rbac.schemas import (
    AssignRole,
    CapabilitiesView,
    RoleCommand,
    RoleOption,
    RoleView,
    UpdateRole,
)
from app.rbac.service import RoleService
from app.settings.schemas import SettingsChangePage, SettingsSection, SettingsView
from app.settings.service import SettingsService
from app.tenants.getting_started import GettingStarted, GettingStartedService
from app.voice.greeting_audio import GREETING_SECTIONS, greeting_warmer
from app.voice.voices import VoiceOption, list_voices, uses_own_voice_account, voice_key

router = APIRouter(prefix="/api/v1", tags=["settings"])


@router.get("/settings")
async def get_settings(context: Context, database: DatabaseDependency) -> SettingsView:
    return await SettingsService(database.session_factory).get(context)


@router.put("/settings/{section}")
async def save_settings(
    section: SettingsSection,
    value: Annotated[JsonValue, Body()],
    request: Request,
    context: Context,
    database: DatabaseDependency,
) -> SettingsView:
    """Save one section. It takes effect at once; calls already in progress are not changed."""
    saved = await SettingsService(database.session_factory, request.app.state.settings).save(
        context, section, value
    )
    if section in GREETING_SECTIONS:
        # The next caller hears the new greeting without waiting for it to be made.
        greeting_warmer(request.app).schedule(request.app, context.tenant_id)
    return saved


@router.get("/settings/voices")
async def receptionist_voices(
    request: Request, context: Context, database: DatabaseDependency
) -> list[VoiceOption]:
    """Voices the receptionist can speak with, each with a sample to listen to.

    Empty when the clinic's calls do not use ElevenLabs, or its key cannot list voices.
    On the platform's voice account, only the voices administrators allowed (if any).
    """
    require_permission(context, Permission.SETTINGS_READ)
    settings = request.app.state.settings
    key = await voice_key(request.app, settings, context.tenant_id)
    voices = await list_voices(key) if key is not None else []
    if voices and not await uses_own_voice_account(request.app, context.tenant_id):
        async with database.session_factory.begin() as session:
            allowed = await allowed_ids(session)
        if allowed:
            voices = [voice for voice in voices if voice.id in allowed]
    return voices


@router.get("/settings/history")
async def settings_history(
    context: Context, database: DatabaseDependency, limit: Limit = 50, cursor: Cursor = None
) -> SettingsChangePage:
    return await SettingsService(database.session_factory).history(context, limit, cursor)


@router.get("/notifications/messages")
async def message_log(
    request: Request,
    context: Context,
    database: DatabaseDependency,
    limit: Limit = 50,
    cursor: Cursor = None,
    status: Status | None = None,
    channel: Literal["sms", "email"] | None = None,
) -> Page[MessageView]:
    """Messages sent to patients, newest first, with what became of each."""
    offset = decode_cursor(cursor)
    rows = await NotificationService(
        UnitOfWork(database.session_factory), request.app.state.settings
    ).log(context, limit + 1, offset, status=status, channel=channel)
    return page(rows, limit, offset)


@router.post("/notifications/test", status_code=201)
async def send_test_message(
    command: TestMessage, request: Request, context: Context, database: DatabaseDependency
) -> MessageView:
    """Send the clinic's confirmation wording, with sample details, to one address."""
    return await NotificationService(
        UnitOfWork(database.session_factory), request.app.state.settings
    ).send_test(context, command)


@router.get("/getting-started")
async def getting_started(context: Context, database: DatabaseDependency) -> GettingStarted:
    """What a new clinic still has to do, worked out from what it has done."""
    return await GettingStartedService(database.session_factory).get(context)


@router.get("/capabilities")
async def capabilities(context: Context) -> CapabilitiesView:
    return CapabilitiesView(
        actor_id=context.platform_user_id
        if context.actor_type == ActorType.PLATFORM_SUPPORT
        else context.actor_id,
        role_id=context.role_id,
        role_name=context.role_name or "Platform administrator",
        permissions=[
            permission for permission in Permission if permission.value in context.capabilities
        ],
    )


@router.get("/permissions")
async def permissions(context: Context) -> list[dict[str, object]]:
    require_permission(context, Permission.ROLE_READ)
    return permission_catalog()


@router.get("/roles")
async def roles(context: Context, database: DatabaseDependency) -> list[RoleView]:
    return await RoleService(database.session_factory).list(context)


@router.post("/roles", status_code=201)
async def create_role(
    command: RoleCommand, context: Context, database: DatabaseDependency
) -> RoleView:
    return await RoleService(database.session_factory).save(context, command)


@router.put("/roles/{identity}")
async def update_role(
    identity: UUID, command: UpdateRole, context: Context, database: DatabaseDependency
) -> RoleView:
    return await RoleService(database.session_factory).save(context, command, identity)


@router.delete("/roles/{identity}", status_code=204)
async def delete_role(
    identity: UUID,
    context: Context,
    database: DatabaseDependency,
    revision: Annotated[int, Query(ge=1)],
) -> Response:
    await RoleService(database.session_factory).delete(context, identity, revision)
    return Response(status_code=204)


@router.put("/users/{identity}/role", status_code=204)
async def assign_role(
    identity: UUID, command: AssignRole, context: Context, database: DatabaseDependency
) -> Response:
    await RoleService(database.session_factory).assign(context, identity, command.role_id)
    return Response(status_code=204)


@router.get("/users/assignable-roles")
async def assignable_roles(context: Context, database: DatabaseDependency) -> list[RoleOption]:
    return list(await RoleService(database.session_factory).assignable(context))
