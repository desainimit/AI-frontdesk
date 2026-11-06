"""What Super Admin may read across clinics, and what stays inside each clinic."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select

from app.calls.models import Call, PhoneNumber
from app.core.database.rls import set_tenant_scope
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import NotFoundError
from app.identity.sessions import platform_scope
from app.platform.calls import PlatformCallService
from app.platform.flags import PlatformFlagService, SetClinicFlag
from app.platform.policies import PlatformContext, PlatformRole
from app.postcall.models import CallTranscript, PostCallReport
from app.support.announcements import (
    ClinicAnnouncementService,
    PlatformAnnouncementService,
    SaveAnnouncement,
)
from app.support.models import Announcement, SupportMessage, SupportTicket
from app.support.tickets import ClinicSupportService, OpenTicket, PlatformSupportService, Reply
from app.tenants.service import TenantService
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy
from tests.integration.workspaces import create_platform_admin

SECRET = "Caller said their date of birth is 1 May 1980"


async def administrator(tenancy: TenancyFixture) -> PlatformContext:
    signed_in = await create_platform_admin(tenancy.admin)
    return PlatformContext(
        signed_in.account_id, signed_in.session_id, uuid4(), PlatformRole.SUPER_ADMIN
    )


async def test_platform_sees_call_details_but_never_what_was_said(
    tenancy: TenancyFixture,
) -> None:
    admin = await administrator(tenancy)
    tenant = tenancy.a.tenant_id
    async with tenancy.admin.begin() as session:
        await set_tenant_scope(session, tenant)
        phone = PhoneNumber(tenant_id=tenant, number="+1" + str(uuid4().int)[:10])
        session.add(phone)
        await session.flush()
        now = datetime.now(UTC)
        call = Call(
            tenant_id=tenant,
            phone_number_id=phone.id,
            provider_call_id="CA" + uuid4().hex,
            caller_number="+15550100142",
            status="completed",
            started_at=now,
            ended_at=now,
        )
        session.add(call)
        await session.flush()
        session.add_all(
            [
                CallTranscript(
                    tenant_id=tenant, call_id=call.id, snapshot={"turns": [{"text": SECRET}]}
                ),
                PostCallReport(
                    tenant_id=tenant,
                    call_id=call.id,
                    call_ended_at=now,
                    summary=SECRET,
                    outcome={
                        "resolution": "transferred",
                        "safety_decision": "continue",
                        "follow_up": None,
                    },
                    transcript_digest="0" * 64,
                    turn_count=2,
                ),
            ]
        )
    try:
        rows = await PlatformCallService(tenancy.database.session_factory).list(
            admin, "recent", 50, 0, review=True, tenant_id=tenant
        )
        found = next(row for row in rows if row.id == call.id)
        assert found.caller_tail == "142" and found.review == ["transferred"]
        assert SECRET not in found.model_dump_json()

        # Through the API login, the tables themselves stay one clinic at a time.
        async with tenancy.database.session_factory.begin() as session:
            await platform_scope(session, admin)
            for table in (Call, PostCallReport, CallTranscript):
                assert await session.scalar(select(func.count()).select_from(table)) == 0
    finally:
        async with tenancy.admin.begin() as session:
            await set_tenant_scope(session, tenant)
            await session.execute(delete(PostCallReport).where(PostCallReport.call_id == call.id))
            await session.execute(delete(CallTranscript).where(CallTranscript.call_id == call.id))


async def test_support_announcements_and_flags_stay_with_their_clinic(
    tenancy: TenancyFixture,
) -> None:
    admin = await administrator(tenancy)
    sessions = tenancy.database.session_factory
    a, b = tenancy.context(tenancy.a), tenancy.context(tenancy.b)
    clinic_support, platform_support = (
        ClinicSupportService(sessions),
        PlatformSupportService(sessions),
    )
    announcements = PlatformAnnouncementService(sessions)
    flags = PlatformFlagService(sessions)
    ticket = await clinic_support.open(
        a, OpenTicket(subject="Calls are not arriving", body="Since this morning")
    )
    banner = await announcements.create(
        admin, SaveAnnouncement(title="Only for A", everyone=False, tenant_ids=[a.tenant_id])
    )
    try:
        # Support tickets: the other clinic sees nothing; the platform sees and answers.
        assert await clinic_support.tickets(b, 50, 0) == []
        with pytest.raises(NotFoundError):
            await clinic_support.get(b, ticket.id)
        queue = await platform_support.queue(admin, 50, 0, tenant_id=a.tenant_id)
        assert [row.id for row in queue] == [ticket.id]
        await platform_support.reply(admin, ticket.id, Reply(body="We are looking at it"))
        assert await clinic_support.waiting(a) == 1
        thread = await clinic_support.get(a, ticket.id)
        assert thread.status == "waiting" and thread.messages[-1].from_platform
        assert thread.messages[-1].author == ""

        # A chosen-clinics banner reaches only its clinic, until that person closes it.
        shown = ClinicAnnouncementService(sessions)
        assert banner.id in [item.id for item in await shown.showing(a)]
        assert banner.id not in [item.id for item in await shown.showing(b)]
        await shown.dismiss(a, banner.id)
        assert banner.id not in [item.id for item in await shown.showing(a)]

        # A flag chosen for one clinic is only that clinic's.
        await flags.set_clinic(admin, "web_chat", a.tenant_id, SetClinicFlag(on=True))
        tenants = TenantService(UnitOfWork(sessions))
        assert "web_chat" in (await tenants.current(a)).features
        assert "web_chat" not in (await tenants.current(b)).features
    finally:
        await flags.set_clinic(admin, "web_chat", a.tenant_id, SetClinicFlag(on=False))
        async with tenancy.admin.begin() as session:
            await session.execute(delete(Announcement).where(Announcement.id == banner.id))
        async with tenancy.admin.begin() as session:
            await set_tenant_scope(session, a.tenant_id)
            await session.execute(
                delete(SupportMessage).where(SupportMessage.ticket_id == ticket.id)
            )
            await session.execute(delete(SupportTicket).where(SupportTicket.id == ticket.id))
