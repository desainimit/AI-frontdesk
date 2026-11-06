"""Calls across clinics for the Conversations page: when, how they ended, no words.

Reads only the `platform_calls` view (migration 0019). Opening a call's transcript
goes through a support visit into the clinic, which is logged route by route.
"""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import DateTime, String, Uuid, and_, column, or_, select, table
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.identity.sessions import platform_scope
from app.platform.models import PlatformAuditEvent
from app.platform.policies import PlatformContext, PlatformPermission, require_platform_permission
from app.tenants.models import Tenant

CallState = Literal["live", "recent"]
ReviewReason = Literal[
    "transferred", "needs_follow_up", "unavailable", "safety", "human_review", "failed"
]

# A call still marked active after this long lost its ending; it isn't shown as live.
LIVE_WINDOW = timedelta(hours=2)

calls = table(
    "platform_calls",
    column("id", Uuid),
    column("tenant_id", Uuid),
    column("status", String),
    column("created_at", DateTime(timezone=True)),
    column("started_at", DateTime(timezone=True)),
    column("ended_at", DateTime(timezone=True)),
    column("end_reason", String),
    column("caller_tail", String),
    column("resolution", String),
    column("safety_decision", String),
    column("follow_up", String),
)
c = calls.c

NEEDS_REVIEW = or_(
    c.resolution.in_(("transferred", "needs_follow_up", "unavailable")),
    and_(c.safety_decision.is_not(None), c.safety_decision != "continue"),
    c.follow_up == "human_review",
    c.status == "failed",
)


class PlatformCall(BaseModel):
    id: UUID
    tenant_id: UUID
    clinic: str
    # The last three digits only, e.g. "142"; null when the number was withheld.
    caller_tail: str | None
    status: str
    started_at: datetime | None
    ended_at: datetime | None
    duration_seconds: int | None
    end_reason: str | None
    resolution: str | None
    review: list[ReviewReason]


def _review(row: dict[str, object]) -> list[ReviewReason]:
    found: list[ReviewReason] = []
    resolution = row["resolution"]
    if resolution == "transferred":
        found.append("transferred")
    elif resolution == "needs_follow_up":
        found.append("needs_follow_up")
    elif resolution == "unavailable":
        found.append("unavailable")
    if row["safety_decision"] not in (None, "continue"):
        found.append("safety")
    if row["follow_up"] == "human_review":
        found.append("human_review")
    if row["status"] == "failed":
        found.append("failed")
    return found


class PlatformCallService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def list(
        self,
        context: PlatformContext,
        state: CallState,
        limit: int,
        offset: int,
        *,
        review: bool = False,
        tenant_id: UUID | None = None,
    ) -> list[PlatformCall]:
        """Live calls (newest first), or ended ones, optionally only those worth a look."""
        require_platform_permission(context, PlatformPermission.TENANT_READ)
        now = datetime.now(UTC)
        async with self._sessions.begin() as db:
            await platform_scope(db, context)
            query = select(calls, Tenant.name).join(Tenant, Tenant.id == c.tenant_id)
            if state == "live":
                query = query.where(
                    c.ended_at.is_(None),
                    c.status.in_(("received", "active")),
                    c.created_at > now - LIVE_WINDOW,
                ).order_by(c.created_at.desc(), c.id)
            else:
                query = query.where(c.ended_at.is_not(None)).order_by(c.ended_at.desc(), c.id)
                if review:
                    query = query.where(NEEDS_REVIEW)
            if tenant_id is not None:
                query = query.where(c.tenant_id == tenant_id)
            rows = (await db.execute(query.limit(limit).offset(offset))).mappings().all()
            db.add(
                PlatformAuditEvent(
                    user_id=context.user_id, action="calls_viewed", request_id=context.request_id
                )
            )
        return [
            PlatformCall(
                id=row["id"],
                tenant_id=row["tenant_id"],
                clinic=row["name"],
                caller_tail=row["caller_tail"],
                status=row["status"],
                started_at=row["started_at"],
                ended_at=row["ended_at"],
                duration_seconds=(
                    int((row["ended_at"] - row["started_at"]).total_seconds())
                    if row["started_at"] and row["ended_at"]
                    else None
                ),
                end_reason=row["end_reason"],
                resolution=row["resolution"],
                review=_review(dict(row)),
            )
            for row in rows
        ]
