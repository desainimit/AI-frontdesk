# Workspace industries

A platform administrator selects Medical Clinic, Med Spa / Aesthetic Clinic, Hair Salon, Beauty Salon, Nail Salon, Massage & Spa, or Wellness Center when creating a workspace. Existing workspaces and creation requests that omit the type use Clinic. Business type is fixed at creation. Changing it later would require reviewing published content, service assignments, and instructions already in use.

## Storage and APIs

The source of truth is the top-level `business_type` in `tenant_settings.document`. Migration `0038_salon_wellness` extends the permitted values and keeps older documents without the key valid. The normal settings API edits individual sections. Industry is outside those writable sections. Apply the migration and update the API, workers, and frontend before creating Salon & Wellness workspaces. Older readers use strict settings schemas. The downgrade requires resolving any new industry rows first. It leaves tenant industries untouched if validation fails.

- `GET /api/v1/platform/business-types` returns the built-in terminology and onboarding material to authorized platform users.
- `POST /api/v1/platform/workspaces` accepts `business_type`. Clinic retains the platform defaults and named clinic templates. Other industries use built-in starter settings. The existing idempotency key also covers the industry choice.
- `GET /api/v1/tenants/current` returns the authorized workspace's industry descriptor. The existing workspace detail and settings responses expose the stored type.
- All industries share service, provider, availability, booking, lead ticket, follow-up, messaging, knowledge, reporting and billing infrastructure. Industry selection grants no permissions and enables no external integrations.

## Preparing a Med Spa

The initial editable service is a 30-minute consultation. Confirm its duration, description and assigned practitioners. Enter the practice's locations, local time zone and actual hours before setting practitioner schedules. Use the knowledge step to draft the practice FAQs. Enter confirmed fees and currencies, deposit and cancellation terms, approved preparation information, staff titles and the appropriate staffed contact. Review the draft before publishing.

The shared AI policy uses the Med Spa booking instructions and separate fixed safety rules for this industry. Tenant-written instructions and documents have lower priority. Existing identity verification, explicit booking confirmation and emergency handling apply on all supported channels.

Before live onboarding, exercise the practice's actual configuration through a phone call and a text conversation. Check a confirmed booking, changes and cancellations, an unknown price, a practitioner callback and an emergency escalation using the intended country, phone route and language. Provider-backed verification requires configured services.

## Preparing a salon or wellness business

- Review the suggested services in Settings. They start inactive with example durations and blank prices. Edit their category, description, published price or range with currency, duration, buffer and assigned staff. The buffer is included in the time reserved on the appointment and staff calendar. Existing services start with a zero-minute buffer.
- Set business hours, staff schedules and booking rules. Clients can choose a staff member. Add a service for each bookable variant, such as a longer manicure with nail art or a 60-minute massage. Edit the receptionist instructions and use the draft FAQ to publish approved preparation, policies, package details and escalation contacts.
- New workspaces start in setup so the owner can review details before activation. Individual appointments use the existing availability, confirmation, cancellation, rescheduling and notification workflows. Staff can arrange recurring individual appointments through the existing repeat workflow.
- When enabled, the receptionist can add a client to a waiting list or book one available class seat. Staff coordinate couples, linked bookings, repeat series and package sales. Assign package sales and redemption rights separately from refund administration.

## Booking rules shared across industries

Set the usual start interval and change policy first. Add exceptions only for different locations, staff or services. A service setting takes priority over staff, then location, then the business default. A staff-only restriction always applies. An earlier visit requirement checks the same person's completed history. Scheduling an earlier visit cannot establish clinical clearance or consent.

Set a service capacity for a class. Add weekly start times to restrict sessions to the location's local timetable. Hours, holidays and room availability still apply. A private visit reserves the staff member and shared resources through cleanup. The client's time ends when service finishes. Existing records without a separate service end retain their reserved end.
