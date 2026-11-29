from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient

from tests.integration.identity_harness import IdentityHarness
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
        assert {entry["business_type"] for entry in catalog.json()} == {"clinic", "med_spa"}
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
