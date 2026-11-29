from app.auth.context import RequestContext
from app.auth.policies import Permission, require_permission
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import NotFoundError
from app.settings.industries import INDUSTRIES
from app.tenants.schemas import CurrentTenantView, TenantView


class TenantService:
    def __init__(self, unit_of_work: UnitOfWork) -> None:
        self._uow = unit_of_work

    async def current(self, context: RequestContext) -> CurrentTenantView:
        require_permission(context, Permission.TENANT_READ)
        async with self._uow.transaction(context) as transaction:
            current = await transaction.tenants.current()
            if current is None:
                raise NotFoundError()
            tenant, business_type = current
            view = TenantView.model_validate(tenant)
            features = await transaction.tenants.features()
            return CurrentTenantView(
                **view.model_dump(), features=features, industry=INDUSTRIES[business_type]
            )
