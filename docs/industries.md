# Clinic and Med Spa workspaces

A platform administrator selects Medical Clinic or Med Spa / Aesthetic Clinic when creating a workspace. Existing workspaces and creation requests that omit the type use Clinic. Business type is fixed at creation. Changing it later would require reviewing published content, service assignments, and instructions already in use.

## Storage and APIs

The source of truth is the top-level `business_type` in `tenant_settings.document`. Migration `0037_business_type` validates explicit values and accepts older documents without the key. The normal settings API edits individual sections. Industry is outside those writable sections. Apply the migration and upgrade all API servers and workers before creating Med Spa workspaces. Older readers use strict settings schemas.

- `GET /api/v1/platform/business-types` returns the built-in terminology and onboarding material to authorized platform users.
- `POST /api/v1/platform/workspaces` accepts `business_type`. Clinic retains the platform defaults and named clinic templates. Med Spa uses its own starter settings. The existing idempotency key also covers the industry choice.
- `GET /api/v1/tenants/current` returns the authorized workspace's industry descriptor. The existing workspace detail and settings responses expose the stored type.
- Both industries share service, provider, availability, booking, lead ticket, follow-up, messaging, knowledge, reporting and billing infrastructure. Industry does not grant permissions, enable integrations, or alter tool authorization.

## Preparing a Med Spa

The initial editable service is a 30-minute consultation. Confirm its duration, description and assigned practitioners. Enter the practice's locations, local time zone and actual hours before setting practitioner schedules. Use the knowledge step to draft the practice FAQs. Enter confirmed fees and currencies, deposit and cancellation terms, approved preparation information, staff titles and the appropriate staffed contact. Review the draft before publishing.

The shared AI policy uses the Med Spa booking instructions and separate fixed safety rules for this industry. Tenant-written instructions and documents have lower priority. Existing identity verification, explicit booking confirmation and emergency handling apply on all supported channels.

Before live onboarding, exercise the practice's actual configuration through a phone call and a text conversation. Check a confirmed booking, changes and cancellations, an unknown price, a practitioner callback and an emergency escalation using the intended country, phone route and language. Provider-backed verification requires configured services.
