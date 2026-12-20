from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from app.appointments.availability import AvailabilityService
from app.appointments.commands import CancelAppointment, RescheduleAppointment, SlotQuery
from app.appointments.service import AppointmentService
from app.core.database.unit_of_work import UnitOfWork
from app.core.errors import NotFoundError
from app.identity.sessions import authenticate_workspace
from app.settings.industries import INDUSTRIES, SALON_TEMPLATES, BusinessType
from tests.integration.identity_harness import IdentityHarness
from tests.integration.test_domain import seed
from tests.integration.test_support_access import application, open_workspace
from tests.integration.test_tenancy import TenancyFixture
from tests.integration.test_tenancy import pytestmark as pytestmark
from tests.integration.test_tenancy import tenancy as tenancy


async def test_industry_creation_retry_and_isolation(tenancy: TenancyFixture) -> None:
    admin = await IdentityHarness(tenancy).admin()
    app = application(tenancy)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1/") as client,
    ):
        assert (await client.get("platform/business-types")).status_code == 401
        assert (
            await client.get("platform/business-types", headers=tenancy.a.headers)
        ).status_code == 403
        client.headers.update(admin.headers)
        catalog = await client.get("platform/business-types")
        assert {entry["business_type"] for entry in catalog.json()} == set(BusinessType)
        payload = {
            "name": "Aesthetic Practice",
            "business_type": "med_spa",
            "timezone": "Europe/London",
            "send_invitation": False,
            "owner": {"email": f"{uuid4()}@example.test", "display_name": "Owner"},
        }
        key = {"Idempotency-Key": str(uuid4())}
        for invalid in ({"business_type": "salon"}, {"template_id": str(uuid4())}):
            assert (
                await client.post("platform/workspaces", json={**payload, **invalid}, headers=key)
            ).status_code == 422
        created = await client.post("platform/workspaces", json=payload, headers=key)
        assert created.status_code == 201, created.text
        target = created.json()["workspace"]
        retry = await client.post("platform/workspaces", json=payload, headers=key)
        assert retry.json()["workspace"]["id"] == target["id"]
        assert target["business_type"] == "med_spa"
        clinic_payload = {key: value for key, value in payload.items() if key != "business_type"}
        clinic_key = {"Idempotency-Key": str(uuid4())}
        clinic = await client.post("platform/workspaces", json=clinic_payload, headers=clinic_key)
        assert clinic.status_code == 201
        assert clinic.json()["workspace"]["business_type"] == "clinic"
        explicit = await client.post(
            "platform/workspaces",
            json={**clinic_payload, "business_type": "clinic"},
            headers=clinic_key,
        )
        assert explicit.json()["workspace"]["id"] == clinic.json()["workspace"]["id"]
        other = await client.get("tenants/current", headers=tenancy.b.headers)
        assert other.json()["industry"]["business_type"] == "clinic"
        assert (
            await client.get(f"platform/workspaces/{target['id']}", headers=tenancy.b.headers)
        ).status_code == 403
        await open_workspace(client, UUID(target["id"]), "Verify practice setup")
        current = (await client.get("tenants/current")).json()
        assert current["industry"]["person"] == "Client"
        services = (await client.get("services")).json()
        assert services["items"][0]["name"] == "Consultation"
        settings = (await client.get("settings")).json()["settings"]
        assert settings["business_type"] == "med_spa"
        assert (
            await client.put(
                "settings/clinic", json={**settings["clinic"], "business_type": "clinic"}
            )
        ).status_code == 422
        saved = await client.put(
            "settings/clinic", json={**settings["clinic"], "description": "Practice details"}
        )
        assert saved.json()["settings"]["business_type"] == "med_spa"
        other_settings = await client.get("settings", headers=tenancy.b.headers)
        assert other_settings.json()["settings"]["clinic"]["description"] != "Practice details"


@pytest.mark.parametrize("industry", list(SALON_TEMPLATES))
async def test_salon_workspace_service_and_booking_lifecycle(
    tenancy: TenancyFixture, industry: BusinessType
) -> None:
    admin = await IdentityHarness(tenancy).admin()
    app = application(tenancy)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test/api/v1/", headers=admin.headers
        ) as client,
    ):
        created = await client.post(
            "platform/workspaces",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "name": INDUSTRIES[industry].display_name,
                "business_type": industry,
                "timezone": "Asia/Kolkata",
                "go_live": True,
                "send_invitation": False,
                "owner": {"email": f"{uuid4()}@example.test", "display_name": "Owner"},
            },
        )
        assert created.status_code == 201, created.text
        workspace = created.json()["workspace"]
        assert workspace["service_state"] == "setup"
        assert created.json()["warnings"][0]["step"] == "go_live"
        await open_workspace(client, UUID(workspace["id"]), "Verify business setup")
        current = (await client.get("tenants/current")).json()
        assert current["industry"]["provider"] == INDUSTRIES[industry].provider
        assert current["industry"]["knowledge_template"]
        services = (await client.get("services")).json()["items"]
        assert {(row["category"], row["name"], row["duration_minutes"]) for row in services} == set(
            SALON_TEMPLATES[industry].services
        )
        assert all(not row["is_active"] and row["price_display"] == "" for row in services)

        context = await authenticate_workspace(
            tenancy.database.session_factory, admin.token.get_secret_value(), uuid4()
        )
        uow = UnitOfWork(tenancy.database.session_factory)
        domain = await seed(uow, context)
        row = services[0]
        service_id = UUID(row.pop("id"))
        availability = AvailabilityService(uow)
        query = SlotQuery(starts_at=domain.start, ends_at=domain.start + timedelta(hours=2))
        with pytest.raises(NotFoundError):
            await availability.slots(context, domain.provider_id, query, service_id)
        for invalid in ({"buffer_minutes": 7}, {"provider_ids": [str(uuid4())]}):
            response = await client.put(f"services/{service_id}", json={**row, **invalid})
            assert response.status_code == 422
        response = await client.put(
            f"services/{service_id}",
            json={
                **row,
                "duration_minutes": 30,
                "buffer_minutes": 10,
                "is_active": True,
                "price_display": "INR 800-1200",
                "provider_ids": [str(domain.provider_id)],
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["price_display"] == "INR 800-1200"
        other = tenancy.context(tenancy.b)
        with pytest.raises(NotFoundError):
            await availability.slots(other, domain.provider_id, query, service_id)
        slots = await availability.slots(context, domain.provider_id, query, service_id)
        assert len(slots) == 3
        assert slots[0].ends_at - slots[0].starts_at == timedelta(minutes=40)
        appointments = AppointmentService(uow)
        booked = await appointments.book(
            context, domain.booking().model_copy(update={"service_id": service_id})
        )
        assert booked.ends_at == slots[0].ends_at
        moved = await appointments.reschedule(
            context,
            booked.id,
            RescheduleAppointment(starts_at=slots[1].starts_at, expected_version=1),
        )
        assert moved.ends_at == slots[1].ends_at
        cancelled = await appointments.cancel(
            context, booked.id, CancelAppointment(expected_version=2)
        )
        assert cancelled.status == "cancelled"


async def test_industry_template_settings_are_copied_once_and_cannot_cross_industries(
    tenancy: TenancyFixture,
) -> None:
    admin = await IdentityHarness(tenancy).admin()
    app = application(tenancy)
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test/api/v1/", headers=admin.headers
        ) as client,
    ):
        endpoint = "platform/templates"
        name = f"Studio {uuid4().hex}"
        created = await client.post(endpoint, json={"name": name, "business_type": "hair_salon"})
        assert created.status_code == 201, created.text
        template = created.json()
        identity, defaults = template["id"], template["defaults"]
        assert defaults["business_type"] == template["business_type"] == "hair_salon"
        defaults["scheduling"].update(
            waitlist_enabled=True, offer_minutes=50, linked_bookings_enabled=True
        )
        update = {"name": name, "defaults": defaults}
        assert (await client.put(f"{endpoint}/{identity}", json=update)).status_code == 200
        payload = {
            "name": "Studio",
            "timezone": "Australia/Sydney",
            "template_id": identity,
            "send_invitation": False,
            "owner": {"email": f"{uuid4()}@example.test", "display_name": "Owner"},
        }
        key = {"Idempotency-Key": str(uuid4())}
        mismatch = await client.post(
            "platform/workspaces", json={**payload, "business_type": "med_spa"}, headers=key
        )
        assert mismatch.status_code == 422
        saved = await client.post(
            "platform/workspaces", json={**payload, "business_type": "hair_salon"}, headers=key
        )
        assert saved.status_code == 201, saved.text
        defaults["scheduling"].update(waitlist_enabled=False, offer_minutes=15)
        assert (await client.put(f"{endpoint}/{identity}", json=update)).status_code == 200
        await open_workspace(
            client, UUID(saved.json()["workspace"]["id"]), "Verify template isolation"
        )
        rules = (await client.get("settings")).json()["settings"]["scheduling"]
        assert rules["waitlist_enabled"] and rules["offer_minutes"] == 50
        assert rules["linked_bookings_enabled"]
