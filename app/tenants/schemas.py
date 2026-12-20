from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.settings.industries import Industry


class TenantView(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    name: str
    is_active: bool
    created_at: datetime
    service_state: str


class CurrentTenantView(TenantView):
    # Feature flags switched on for this clinic (app/platform/flags.py).
    features: list[str] = []
    industry: Industry
    waitlist_enabled: bool = True
    walk_ins_enabled: bool = True
    recurrence_enabled: bool = True
    max_occurrences: int = 12
    linked_bookings_enabled: bool = False
