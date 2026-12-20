from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel

from app.api.dependencies import SessionToken, get_resources
from app.api.tenancy import Cursor, DatabaseDependency, Limit, Search, Since, Until
from app.core.database.pages import Page, decode_cursor, page
from app.core.security.rate_limit import enforce_rate_limit
from app.identity.schemas import OpenWorkspace, SupportVisit
from app.identity.service import IdentityService
from app.identity.sessions import authenticate_platform
from app.integrations.catalog import ProviderCatalogEntry, Purpose, catalog_entries
from app.notifications.service import MessageView, PlatformMessageLog, Status
from app.platform.activity import (
    ActivityFilter,
    ClinicActivity,
    OpenVisit,
    PlatformActivity,
    PlatformActivityService,
)
from app.platform.calls import CallState, PlatformCall, PlatformCallService
from app.platform.connections import (
    ConnectionView,
    PlatformConnectionService,
    ProductSettings,
    SaveConnection,
    TestMail,
)
from app.platform.defaults import DefaultsView, WorkspaceDefaults, WorkspaceDefaultsService
from app.platform.flags import (
    ClinicFlag,
    FeatureKey,
    FlagView,
    PlatformFlagService,
    SaveFlag,
    SetClinicFlag,
)
from app.platform.health import SystemHealth, SystemHealthService
from app.platform.people import AccountState, AccountStatus, PlatformAccount, PlatformPeopleService
from app.platform.phones import (
    AssignNumber,
    AvailableNumber,
    BuyNumber,
    FindNumbers,
    PhoneProvider,
    PlatformNumber,
    PlatformPhoneService,
)
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.platform.templates import (
    NewTemplate,
    PlatformTemplateService,
    SaveTemplate,
    TemplateSummary,
    TemplateView,
)
from app.platform.tenants import PlatformTenantService, TenantStatusCommand
from app.platform.usage import ClinicTokens, DayTokens, PlatformUsageService, valid_range
from app.platform.voices import PlatformVoiceService, SaveVoices, VoicesView
from app.platform.workspaces import (
    CreatedWorkspace,
    NewWorkspace,
    Owner,
    WorkspaceService,
    WorkspaceView,
)
from app.settings.industries import INDUSTRIES, Industry
from app.tenants.schemas import TenantView

router = APIRouter(prefix="/api/v1/platform", tags=["platform"])

PLATFORM_REQUESTS_PER_MINUTE = 120


class ChecklistItem(BaseModel):
    # email, telephony, stt, tts, llm, app_address or call_address
    key: str
    done: bool
    needed_for: Literal["invitations", "calls"]


async def get_platform_context(
    request: Request, token: SessionToken, database: DatabaseDependency
) -> PlatformContext:
    """The signed-in platform administrator; anyone else is refused."""
    context = await authenticate_platform(
        database.session_factory, token, UUID(request.state.request_id)
    )
    await enforce_rate_limit(
        get_resources(request).redis,
        enabled=request.app.state.rate_limits,
        scope="platform_api",
        identity=str(context.user_id),
        limit=PLATFORM_REQUESTS_PER_MINUTE,
    )
    return context


PlatformIdentity = Annotated[PlatformContext, Depends(get_platform_context)]


@router.post("/workspaces/{tenant_id}/open")
async def open_workspace(
    tenant_id: UUID,
    command: OpenWorkspace,
    request: Request,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> SupportVisit:
    """Start working inside a workspace for a stated reason; ends after 30 minutes."""
    return await IdentityService(
        database.session_factory, request.app.state.settings
    ).open_workspace(context, tenant_id, command)


@router.get("/tenants")
async def tenants(
    context: PlatformIdentity,
    database: DatabaseDependency,
    limit: Limit = 50,
    cursor: Cursor = None,
    q: Search = None,
    is_active: bool | None = None,
    service_state: Literal["setup", "live"] | None = None,
) -> Page[TenantView]:
    offset = decode_cursor(cursor)
    rows = await PlatformTenantService(database.session_factory).list(
        context, limit + 1, offset, q=q, is_active=is_active, service_state=service_state
    )
    return page(rows, limit, offset)


@router.patch("/tenants/{tenant_id}")
async def set_tenant_active(
    tenant_id: UUID,
    command: TenantStatusCommand,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> TenantView:
    return await PlatformTenantService(database.session_factory).set_active(
        context, tenant_id, command
    )


def _workspaces(request: Request, database: DatabaseDependency) -> WorkspaceService:
    return WorkspaceService(
        database.session_factory,
        request.app.state.settings,
        getattr(request.app.state, "provider_transport", None),
    )


IdempotencyKey = Annotated[str, Header(min_length=1, max_length=128)]


@router.post("/workspaces", status_code=201)
async def create_workspace(
    command: NewWorkspace,
    request: Request,
    context: PlatformIdentity,
    database: DatabaseDependency,
    idempotency_key: IdempotencyKey,
) -> CreatedWorkspace:
    """Create a clinic that works at once: settings, roles, appointment types, owner.

    The owner's invitation, a phone number and going live are part of the same request
    when asked for. If one of those cannot be done the clinic is still created and
    `warnings` says what is left. A retry with the same key creates nothing new.
    """
    return await _workspaces(request, database).create(context, command, idempotency_key)


@router.get("/workspaces/{tenant_id}")
async def get_workspace(
    tenant_id: UUID, request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> WorkspaceView:
    return await _workspaces(request, database).get(context, tenant_id)


@router.post("/workspaces/{tenant_id}/invitation")
async def invite_workspace_owner(
    tenant_id: UUID,
    request: Request,
    context: PlatformIdentity,
    database: DatabaseDependency,
    idempotency_key: IdempotencyKey,
) -> WorkspaceView:
    """Send the owner's invitation; a new key sends a fresh link and cancels the last."""
    return await _workspaces(request, database).invite_owner(context, tenant_id, idempotency_key)


@router.put("/workspaces/{tenant_id}/owner")
async def change_workspace_owner(
    tenant_id: UUID,
    command: Owner,
    request: Request,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> WorkspaceView:
    """Correct the owner's name or email while their invitation is unanswered."""
    return await _workspaces(request, database).change_owner(context, tenant_id, command)


@router.get("/defaults")
async def workspace_defaults(
    context: PlatformIdentity, database: DatabaseDependency
) -> DefaultsView:
    """What a new clinic starts with."""
    return await WorkspaceDefaultsService(database.session_factory).get(context)


@router.put("/defaults")
async def save_workspace_defaults(
    command: WorkspaceDefaults, context: PlatformIdentity, database: DatabaseDependency
) -> DefaultsView:
    return await WorkspaceDefaultsService(database.session_factory).save(context, command)


@router.delete("/defaults")
async def reset_workspace_defaults(
    context: PlatformIdentity, database: DatabaseDependency
) -> DefaultsView:
    """Go back to the product's own defaults."""
    return await WorkspaceDefaultsService(database.session_factory).save(context, None)


def _connections(request: Request, database: DatabaseDependency) -> PlatformConnectionService:
    return PlatformConnectionService(
        database.session_factory,
        request.app.state.settings,
        getattr(request.app.state, "integration_verifier", None),
    )


@router.get("/settings")
async def product_settings(
    request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> ProductSettings:
    return await _connections(request, database).product(context)


@router.put("/settings")
async def save_product_settings(
    command: ProductSettings,
    request: Request,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> ProductSettings:
    return await _connections(request, database).save_product(context, command)


@router.get("/connections")
async def platform_connections(
    request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> list[ConnectionView]:
    """The platform's provider accounts: email, phone, speech and AI, with their status."""
    return await _connections(request, database).list(context)


@router.get("/connections/providers")
async def platform_providers(
    request: Request, context: PlatformIdentity
) -> list[ProviderCatalogEntry]:
    require_platform_permission(context, PlatformPermission.TENANT_READ)
    return catalog_entries(platform=True)


@router.put("/connections/{purpose}")
async def save_platform_connection(
    purpose: Purpose,
    command: SaveConnection,
    request: Request,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> ConnectionView:
    """Save the details and check them with the provider in one step."""
    return await _connections(request, database).save(context, purpose, command)


@router.post("/connections/{purpose}/verify")
async def verify_platform_connection(
    purpose: Purpose, request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> ConnectionView:
    return await _connections(request, database).verify(context, purpose)


@router.delete("/connections/{purpose}", status_code=204)
async def remove_platform_connection(
    purpose: Purpose, request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> None:
    await _connections(request, database).remove(context, purpose)


@router.post("/connections/email/test", status_code=204)
async def send_test_mail(
    command: TestMail, request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> None:
    await _connections(request, database).send_test_mail(context, command)


def _phones(request: Request, database: DatabaseDependency) -> PlatformPhoneService:
    return PlatformPhoneService(
        database.session_factory,
        request.app.state.settings,
        getattr(request.app.state, "provider_transport", None),
    )


@router.get("/phone-numbers")
async def platform_numbers(
    request: Request,
    context: PlatformIdentity,
    database: DatabaseDependency,
    provider: PhoneProvider = "twilio",
) -> list[PlatformNumber]:
    """Numbers on the platform's phone account and the clinic each one serves."""
    return await _phones(request, database).numbers(context, provider)


@router.post("/phone-numbers", status_code=201)
async def assign_number(
    command: AssignNumber, request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> PlatformNumber:
    """Give a number to a clinic and point its call webhooks at this application."""
    return await _phones(request, database).assign(context, command)


@router.get("/phone-numbers/available")
async def available_numbers(
    request: Request,
    context: PlatformIdentity,
    database: DatabaseDependency,
    country: str = "IN",
    contains: str = "",
    provider: PhoneProvider = "twilio",
) -> list[AvailableNumber]:
    """Numbers the platform's phone account can buy, with their monthly price."""
    try:
        query = FindNumbers(country=country.upper(), contains=contains, provider=provider)
    except ValueError:
        raise HTTPException(422, "Use a two-letter country code and digits only") from None
    return await _phones(request, database).available(context, query)


@router.post("/phone-numbers/purchase", status_code=201)
async def buy_number(
    command: BuyNumber, request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> PlatformNumber:
    """Buy a number and give it to a clinic. Billed by the phone service each month."""
    return await _phones(request, database).buy(context, command)


@router.post("/phone-numbers/{number}/address")
async def repoint_number(
    number: str, request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> PlatformNumber:
    """Send an assigned number's calls and texts to this application again."""
    return await _phones(request, database).repoint(context, number)


@router.delete("/phone-numbers/{number}", status_code=204)
async def release_number(
    number: str, request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> None:
    await _phones(request, database).release(context, number)


@router.get("/health")
async def system_health(
    request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> SystemHealth:
    """Whether the product is working: the worker, its queues, the receptionist, Redis."""
    redis = getattr(getattr(request.app.state, "resources", None), "redis", None)
    return await SystemHealthService(database.session_factory).read(context, redis)


@router.get("/checklist")
async def platform_checklist(
    request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> list[ChecklistItem]:
    """What still has to be set up before clinics can be created and take calls."""
    connections = {
        view.purpose: view for view in await _connections(request, database).list(context)
    }
    settings = request.app.state.settings
    calls: tuple[Purpose, ...] = (Purpose.TELEPHONY, Purpose.STT, Purpose.TTS, Purpose.LLM)
    return [
        ChecklistItem(
            key="email",
            done=connections[Purpose.EMAIL].status == "verified",
            needed_for="invitations",
        ),
        ChecklistItem(
            key="app_address",
            done=bool(settings.tenant_auth_public_origin),
            needed_for="invitations",
        ),
        *(
            ChecklistItem(
                key=purpose.value,
                done=connections[purpose].status == "verified"
                or (
                    purpose == Purpose.TELEPHONY
                    and connections[Purpose.TELEPHONY_TELNYX].status == "verified"
                ),
                needed_for="calls",
            )
            for purpose in calls
        ),
        ChecklistItem(key="call_address", done=settings.telephony_ready, needed_for="calls"),
    ]


@router.get("/usage")
async def platform_usage(
    context: PlatformIdentity,
    database: DatabaseDependency,
    start: Annotated[date, Query(alias="from")],
    end: Annotated[date, Query(alias="to")],
) -> list[ClinicTokens]:
    """Model tokens each clinic used between two days (UTC), the heaviest first."""
    if not valid_range(start, end):
        raise HTTPException(422, "Invalid usage date range")
    return await PlatformUsageService(database.session_factory).clinics(context, start, end)


@router.get("/usage/{tenant_id}")
async def clinic_usage(
    tenant_id: UUID,
    context: PlatformIdentity,
    database: DatabaseDependency,
    start: Annotated[date, Query(alias="from")],
    end: Annotated[date, Query(alias="to")],
) -> list[DayTokens]:
    """One clinic's model tokens, day by day (UTC)."""
    if not valid_range(start, end):
        raise HTTPException(422, "Invalid usage date range")
    return await PlatformUsageService(database.session_factory).clinic(
        context, tenant_id, start, end
    )


@router.get("/messages")
async def platform_message_log(
    context: PlatformIdentity,
    database: DatabaseDependency,
    limit: Limit = 50,
    cursor: Cursor = None,
    status: Status | None = None,
) -> Page[MessageView]:
    """Messages of every clinic, newest first: what was sent, to whom (masked), and how it went."""
    offset = decode_cursor(cursor)
    rows = await PlatformMessageLog(database.session_factory).log(
        context, limit + 1, offset, status=status
    )
    return page(rows, limit, offset)


@router.get("/accounts")
async def platform_accounts(
    context: PlatformIdentity,
    database: DatabaseDependency,
    limit: Limit = 50,
    cursor: Cursor = None,
    q: Search = None,
    state: AccountState | None = None,
    tenant_id: UUID | None = None,
) -> Page[PlatformAccount]:
    """Every account by email, with the clinics it belongs to."""
    offset = decode_cursor(cursor)
    rows = await PlatformPeopleService(database.session_factory).list(
        context, limit + 1, offset, q=q, state=state, tenant_id=tenant_id
    )
    return page(rows, limit, offset)


@router.get("/accounts/{account_id}")
async def platform_account(
    account_id: UUID, context: PlatformIdentity, database: DatabaseDependency
) -> PlatformAccount:
    return await PlatformPeopleService(database.session_factory).get(context, account_id)


@router.patch("/accounts/{account_id}")
async def update_platform_account(
    account_id: UUID,
    command: AccountStatus,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> PlatformAccount:
    """Lock an account (it is signed out everywhere) or unlock it. Not your own, nor an admin's."""
    return await PlatformPeopleService(database.session_factory).set_active(
        context, account_id, command
    )


@router.post("/accounts/{account_id}/sign-out", status_code=204)
async def sign_out_platform_account(
    account_id: UUID, context: PlatformIdentity, database: DatabaseDependency
) -> None:
    """End every sign-in of another account."""
    await PlatformPeopleService(database.session_factory).sign_out(context, account_id)


@router.get("/activity")
async def platform_activity(
    context: PlatformIdentity,
    database: DatabaseDependency,
    limit: Limit = 50,
    cursor: Cursor = None,
    action: Annotated[str | None, Query(max_length=80)] = None,
    account_id: UUID | None = None,
    tenant_id: UUID | None = None,
    since: Since = None,
    until: Until = None,
) -> Page[PlatformActivity]:
    """The platform activity log, newest first."""
    offset = decode_cursor(cursor)
    where = ActivityFilter(
        action=action, account_id=account_id, tenant_id=tenant_id, since=since, until=until
    )
    rows = await PlatformActivityService(database.session_factory).platform_log(
        context, limit + 1, offset, where
    )
    return page(rows, limit, offset)


@router.get("/workspaces/{tenant_id}/activity")
async def clinic_activity(
    tenant_id: UUID,
    context: PlatformIdentity,
    database: DatabaseDependency,
    limit: Limit = 50,
    cursor: Cursor = None,
    action: Annotated[str | None, Query(max_length=80)] = None,
    since: Since = None,
    until: Until = None,
) -> Page[ClinicActivity]:
    """One clinic's own activity log, newest first."""
    offset = decode_cursor(cursor)
    where = ActivityFilter(action=action, since=since, until=until)
    rows = await PlatformActivityService(database.session_factory).clinic_log(
        context, tenant_id, limit + 1, offset, where
    )
    return page(rows, limit, offset)


@router.get("/visits")
async def open_visits(context: PlatformIdentity, database: DatabaseDependency) -> list[OpenVisit]:
    """Support visits still open, the soonest to end first."""
    return await PlatformActivityService(database.session_factory).visits(context)


@router.delete("/visits/{visit_id}", status_code=204)
async def end_visit(
    visit_id: UUID, context: PlatformIdentity, database: DatabaseDependency
) -> None:
    """Close a support visit now; that administrator stays signed in."""
    await PlatformActivityService(database.session_factory).end_visit(context, visit_id)


@router.get("/calls")
async def platform_calls(
    context: PlatformIdentity,
    database: DatabaseDependency,
    state: CallState = "recent",
    review: bool = False,
    tenant_id: UUID | None = None,
    limit: Limit = 50,
    cursor: Cursor = None,
) -> Page[PlatformCall]:
    """Calls of every clinic without any words: live ones, or ended ones (worth a look only)."""
    offset = decode_cursor(cursor)
    rows = await PlatformCallService(database.session_factory).list(
        context, state, limit + 1, offset, review=review, tenant_id=tenant_id
    )
    return page(rows, limit, offset)


@router.get("/flags")
async def feature_flags(context: PlatformIdentity, database: DatabaseDependency) -> list[FlagView]:
    """Every feature flag, and who has it."""
    return await PlatformFlagService(database.session_factory).all(context)


@router.put("/flags/{key}")
async def save_feature_flag(
    key: FeatureKey, command: SaveFlag, context: PlatformIdentity, database: DatabaseDependency
) -> FlagView:
    """On for everyone, or for exactly the clinics listed."""
    return await PlatformFlagService(database.session_factory).save(context, key, command)


@router.get("/tenants/{tenant_id}/flags")
async def clinic_feature_flags(
    tenant_id: UUID, context: PlatformIdentity, database: DatabaseDependency
) -> list[ClinicFlag]:
    return await PlatformFlagService(database.session_factory).clinic(context, tenant_id)


@router.put("/tenants/{tenant_id}/flags/{key}")
async def set_clinic_feature_flag(
    tenant_id: UUID,
    key: FeatureKey,
    command: SetClinicFlag,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> list[ClinicFlag]:
    """Choose or unchoose one clinic for a feature."""
    return await PlatformFlagService(database.session_factory).set_clinic(
        context, key, tenant_id, command
    )


@router.get("/voices")
async def platform_voices(
    request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> VoicesView:
    """The platform voice account's voices, and the ones clinics may choose."""
    return await PlatformVoiceService(database.session_factory, request.app.state.settings).get(
        context
    )


@router.put("/voices")
async def save_platform_voices(
    command: SaveVoices, request: Request, context: PlatformIdentity, database: DatabaseDependency
) -> VoicesView:
    """Replace the voices clinics may choose; an empty list allows every voice."""
    return await PlatformVoiceService(database.session_factory, request.app.state.settings).save(
        context, command
    )


@router.get("/business-types")
async def business_types(context: PlatformIdentity) -> list[Industry]:
    require_platform_permission(context, PlatformPermission.TENANT_READ)
    return list(INDUSTRIES.values())


@router.get("/templates")
async def clinic_templates(
    context: PlatformIdentity, database: DatabaseDependency
) -> list[TemplateSummary]:
    return await PlatformTemplateService(database.session_factory).all(context)


@router.post("/templates", status_code=201)
async def create_clinic_template(
    command: NewTemplate, context: PlatformIdentity, database: DatabaseDependency
) -> TemplateView:
    """A new template, copied from another one or from the platform's defaults."""
    return await PlatformTemplateService(database.session_factory).create(context, command)


@router.get("/templates/{template_id}")
async def clinic_template(
    template_id: UUID, context: PlatformIdentity, database: DatabaseDependency
) -> TemplateView:
    return await PlatformTemplateService(database.session_factory).get(context, template_id)


@router.put("/templates/{template_id}")
async def save_clinic_template(
    template_id: UUID,
    command: SaveTemplate,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> TemplateView:
    return await PlatformTemplateService(database.session_factory).save(
        context, template_id, command
    )


@router.delete("/templates/{template_id}", status_code=204)
async def delete_clinic_template(
    template_id: UUID, context: PlatformIdentity, database: DatabaseDependency
) -> None:
    """Clinics already created from it keep their settings."""
    await PlatformTemplateService(database.session_factory).delete(context, template_id)
