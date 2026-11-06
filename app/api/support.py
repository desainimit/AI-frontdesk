"""Announcements and support tickets: the clinic side and the platform side."""

from uuid import UUID

from fastapi import APIRouter

from app.api.platform import PlatformIdentity
from app.api.tenancy import Context, Cursor, DatabaseDependency, Limit
from app.core.database.pages import Page, decode_cursor, page
from app.support.announcements import (
    AnnouncementView,
    Banner,
    ClinicAnnouncementService,
    PlatformAnnouncementService,
    SaveAnnouncement,
)
from app.support.tickets import (
    ClinicSupportService,
    ClinicTicketChange,
    OpenTicket,
    PlatformSupportService,
    PlatformTicketChange,
    Reply,
    Status,
    SupportThread,
    SupportTicketView,
)

router = APIRouter(prefix="/api/v1", tags=["support"])


# --- clinic panel


@router.get("/announcements")
async def showing_announcements(context: Context, database: DatabaseDependency) -> list[Banner]:
    """Banners for this clinic right now that the signed-in person hasn't closed."""
    return await ClinicAnnouncementService(database.session_factory).showing(context)


@router.post("/announcements/{announcement_id}/dismiss", status_code=204)
async def dismiss_announcement(
    announcement_id: UUID, context: Context, database: DatabaseDependency
) -> None:
    await ClinicAnnouncementService(database.session_factory).dismiss(context, announcement_id)


@router.get("/support-tickets")
async def support_tickets(
    context: Context, database: DatabaseDependency, limit: Limit = 50, cursor: Cursor = None
) -> Page[SupportTicketView]:
    """This clinic's tickets to the platform team, the latest reply first."""
    offset = decode_cursor(cursor)
    rows = await ClinicSupportService(database.session_factory).tickets(context, limit + 1, offset)
    return page(rows, limit, offset)


@router.get("/support-tickets/waiting")
async def support_tickets_waiting(context: Context, database: DatabaseDependency) -> dict[str, int]:
    """How many tickets have a reply from the platform team the clinic hasn't answered."""
    return {"count": await ClinicSupportService(database.session_factory).waiting(context)}


@router.post("/support-tickets", status_code=201)
async def open_support_ticket(
    command: OpenTicket, context: Context, database: DatabaseDependency
) -> SupportThread:
    return await ClinicSupportService(database.session_factory).open(context, command)


@router.get("/support-tickets/{ticket_id}")
async def support_ticket(
    ticket_id: UUID, context: Context, database: DatabaseDependency
) -> SupportThread:
    return await ClinicSupportService(database.session_factory).get(context, ticket_id)


@router.post("/support-tickets/{ticket_id}/replies", status_code=201)
async def reply_support_ticket(
    ticket_id: UUID, command: Reply, context: Context, database: DatabaseDependency
) -> SupportThread:
    """Add a message; the ticket goes back to the platform team."""
    return await ClinicSupportService(database.session_factory).reply(context, ticket_id, command)


@router.patch("/support-tickets/{ticket_id}")
async def close_support_ticket(
    ticket_id: UUID, command: ClinicTicketChange, context: Context, database: DatabaseDependency
) -> SupportThread:
    return await ClinicSupportService(database.session_factory).close(context, ticket_id, command)


# --- platform


@router.get("/platform/announcements", tags=["platform"])
async def platform_announcements(
    context: PlatformIdentity, database: DatabaseDependency
) -> list[AnnouncementView]:
    return await PlatformAnnouncementService(database.session_factory).all(context)


@router.post("/platform/announcements", status_code=201, tags=["platform"])
async def create_announcement(
    command: SaveAnnouncement, context: PlatformIdentity, database: DatabaseDependency
) -> AnnouncementView:
    return await PlatformAnnouncementService(database.session_factory).create(context, command)


@router.put("/platform/announcements/{announcement_id}", tags=["platform"])
async def save_announcement(
    announcement_id: UUID,
    command: SaveAnnouncement,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> AnnouncementView:
    return await PlatformAnnouncementService(database.session_factory).save(
        context, announcement_id, command
    )


@router.post("/platform/announcements/{announcement_id}/end", tags=["platform"])
async def end_announcement(
    announcement_id: UUID, context: PlatformIdentity, database: DatabaseDependency
) -> AnnouncementView:
    return await PlatformAnnouncementService(database.session_factory).end(context, announcement_id)


@router.delete("/platform/announcements/{announcement_id}", status_code=204, tags=["platform"])
async def delete_announcement(
    announcement_id: UUID, context: PlatformIdentity, database: DatabaseDependency
) -> None:
    await PlatformAnnouncementService(database.session_factory).delete(context, announcement_id)


@router.get("/platform/support", tags=["platform"])
async def platform_support_queue(
    context: PlatformIdentity,
    database: DatabaseDependency,
    limit: Limit = 50,
    cursor: Cursor = None,
    status: Status | None = None,
    tenant_id: UUID | None = None,
) -> Page[SupportTicketView]:
    """Every clinic's tickets: those owed a reply first, the most urgent and oldest on top."""
    offset = decode_cursor(cursor)
    rows = await PlatformSupportService(database.session_factory).queue(
        context, limit + 1, offset, status=status, tenant_id=tenant_id
    )
    return page(rows, limit, offset)


@router.get("/platform/support/{ticket_id}", tags=["platform"])
async def platform_support_ticket(
    ticket_id: UUID, context: PlatformIdentity, database: DatabaseDependency
) -> SupportThread:
    return await PlatformSupportService(database.session_factory).get(context, ticket_id)


@router.post("/platform/support/{ticket_id}/replies", status_code=201, tags=["platform"])
async def platform_support_reply(
    ticket_id: UUID, command: Reply, context: PlatformIdentity, database: DatabaseDependency
) -> SupportThread:
    """Answer the clinic; the ticket then waits on them."""
    return await PlatformSupportService(database.session_factory).reply(context, ticket_id, command)


@router.patch("/platform/support/{ticket_id}", tags=["platform"])
async def platform_support_change(
    ticket_id: UUID,
    command: PlatformTicketChange,
    context: PlatformIdentity,
    database: DatabaseDependency,
) -> SupportThread:
    return await PlatformSupportService(database.session_factory).change(
        context, ticket_id, command
    )
