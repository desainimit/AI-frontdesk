from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.context import RequestContext
from app.settings.industries import BusinessType
from app.settings.models import TenantSettings
from app.tenants.models import Tenant


class TenantRepository:
    def __init__(self, session: AsyncSession, context: RequestContext) -> None:
        self._session = session
        self._context = context

    async def current(self) -> tuple[Tenant, BusinessType] | None:
        row = (
            await self._session.execute(
                select(Tenant, TenantSettings.document["business_type"].as_string())
                .outerjoin(TenantSettings, TenantSettings.tenant_id == Tenant.id)
                .where(Tenant.id == self._context.tenant_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return row[0], BusinessType(row[1] or BusinessType.CLINIC)

    async def features(self) -> list[str]:
        from app.platform.flags import enabled_for

        return list(await enabled_for(self._session, self._context.tenant_id))
