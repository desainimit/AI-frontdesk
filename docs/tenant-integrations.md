# Workspaces and provider connections

Each business may connect its own Twilio, Telnyx, speech, AI model and embeddings accounts. For these providers the platform can supply an account in [platform settings](settings.md). Stripe Checkout requires the business's own verified connection.

Run `python -m app.setup` before starting the API and the worker. It applies every migration, provisions the restricted API and worker logins, and runs the optional Super Admin bootstrap. See [fresh installation](fresh-install.md).

## Required secrets

All of these are platform infrastructure. Inject them from the deployment secret manager; they are never tenant-editable and never stored in PostgreSQL.

| Setting | Needed for | Notes |
| --- | --- | --- |
| `SECRET_ENCRYPTION_KEYS`, `SECRET_ENCRYPTION_ACTIVE_KEY` | Two-step verification, queued email, provider connections | JSON keyring `{"key-id": "<base64 of 32 random bytes>"}`. New data is encrypted with the active key. Keep older key IDs in the keyring until nothing references them. A lost key makes its ciphertext unrecoverable, so back the keyring up separately from the database. |
| `STREAM_TOKEN_KEY` | Integrations with telephony | Independent random value, at least 43 characters. Signs media-stream tokens so a provider secret is never used as an application key. |
| `TENANT_AUTH_PUBLIC_ORIGIN` | Invitation links | The frontend origin. HTTPS outside local/development. |

The API and the worker (`python -m app.worker`) both need the keyring.

## Creating a workspace

A platform administrator creates a clinic in one request; see [creating clinics, patient
messages and calendar sync](clinics-notifications-calendars.md). How the invited owner
accepts and signs in is described in [sign-in and accounts](sign-in.md).

A workspace goes live once every required provider is available: its own connection, or
the platform account.

## Provider connections

Authorized members use `/api/v1/...`; an MFA-verified platform administrator acts on one named tenant through `/api/v1/platform/tenants/{tenant_id}/...` or an audited tenant entry context. These paths call the same validated services. Tenant callers and members lacking the required integration grants are refused.

| Route | Purpose |
| --- | --- |
| `GET /integration-providers` | Supported providers, slots and the allowlisted configuration schema. |
| `GET` / `POST /integrations`, `GET` / `PATCH /integrations/{id}` | Connection metadata and nonsecret configuration. One connection per purpose and slot. |
| `POST /integrations/{id}/credential-versions` | Write-only secret submission (`Idempotency-Key` required). |
| `POST /integrations/{id}/verify` | Check a version against the provider; `activate` (default true) promotes it on success. |
| `POST /integrations/{id}/activate-version` | Promote a version verified within the last hour. |
| `POST /integrations/{id}/disconnect` | Erase every stored secret for the connection and stop routing its numbers. |
| `POST /api/v1/platform/tenants/{tenant_id}/integrations/{id}/use-platform` | Super admin only: clear the clinic override and restore the platform account, including revoked connections. Requires the current `revision`. |
| `GET` / `POST /integrations/{id}/phone-numbers` | List numbers owned by the connected phone account; bind one. |
| `GET /tenants/current/readiness`, `POST /tenants/current/activate`, `POST /tenants/current/deactivate` | Readiness checks and the live switch (platform: `/readiness`, `/activate`, `/deactivate` under the tenant path). |

Supported connections:

| Purpose | Provider | Secrets | Configuration |
| --- | --- | --- | --- |
| `telephony` | `twilio` | `auth_token`; optional `api_key_sid` + `api_key_secret` for REST | `account_identifier` (Account SID) |
| `telephony` (slot `telnyx`) | `telnyx` | `api_key` and `public_key` | `account_identifier` (user UUID), `texml_application_id`, `messaging_profile_id` |
| `stt` | `deepgram`, `azure_speech` | `api_key` / `speech_key` | model and language / region and language |
| `tts` | `elevenlabs`, `azure_speech` | `api_key` / `speech_key` | model and voice / region and voices |
| `llm` | `gemini`, `openrouter` | `api_key` and optional `standby_api_key` | `model` from the platform's allowed models and optional `thinking_level` |
| `payments` | `stripe` | `api_key` and `webhook_secret` | Register `/webhooks/v1/stripe/{tenant_id}` for that business's account |
| `embeddings` | `gemini`, `openrouter` | `api_key` | `gemini-embedding-2` or `openai/text-embedding-3-small`, both at 1536 dimensions to match the index |

Telephony accepts Twilio in `primary` and Telnyx in `telnyx` simultaneously. See [Telephony](telephony.md) for routing and callback setup. Speech has no separate fallback slot.

For model credit failover, use a different key with independent quota at the same provider and permission to process the same business data. Both keys must pass verification. Two keys sharing the same exhausted balance cannot provide credit failover. A reply that has already started streaming cannot be replayed on another account.

Behaviour to rely on:

- Responses contain `has_secret`, a four-character `display_suffix`, `revision`, `status` and timestamps. There is no endpoint that returns a stored secret.
- Each submission is an immutable, encrypted version. Its ciphertext is bound to the tenant, connection, provider, purpose and version number, so it cannot be decrypted under another row.
- Verification calls a fixed provider host with a timeout and no redirects. `verified` promotes (or marks the version promotable), `invalid` marks only that version, and `unavailable` changes nothing so the check can be repeated. A failed or unreachable check never displaces the version that is serving calls.
- Tenants cannot supply URLs, hosts or headers. Azure's region is a closed list and is fixed while a credential exists.
- Every mutating call carries the connection's current `revision`; a stale revision returns 409.
- Disconnecting erases the secrets in our database. It does not revoke the key at the provider; do that in the provider's console.
- In the platform clinic page, **Use platform account** erases all active, pending and retained credentials, clears the clinic account ID and configuration, and restores platform defaults. The connection ID, version history and audit records remain. Reconnecting the clinic's own account uses the same slot with a newer revision.
- Apply migration `0010_integration_platform_reset` before running the updated API (`python -m app.setup`). It adds the explicit connection status without expanding database role grants.
- Switching phone service disables numbers bound to the clinic account. Assign a number owned by the platform account under Platform settings; numbers are never transferred between provider accounts by clearing credentials. Readiness still blocks if the platform connection or an assigned platform number is missing.
- A phone number is bound only after the provider confirms the connected account owns it. The response gives voice, call status and message webhook URLs. Nothing is purchased or reconfigured at the provider.

## How calls use tenant credentials

- The destination number selects a candidate tenant and carrier. The carrier signature and account or messaging profile must match before processing.
- The call row records the connection and credential version it was accepted on. Later status callbacks, the media stream and transfers must authenticate against that same connection.
- Speech, AI-model and embeddings providers are resolved from the call's or job's tenant at the time of use. Circuit breakers are kept per connection, so one tenant's provider failures do not open another tenant's circuit.
- Each provider is the tenant's own verified connection when it has one, otherwise the platform account saved in settings. Another tenant's connection is never used. With neither, the call or job fails (`integration_unavailable`) before the caller hears anything.
- `service_state` is separate from `is_active`. A workspace in `setup` can be administered but receives no calls. `activate` recomputes readiness in the same transaction that flips the state.

## Not covered here

- Platform-managed subaccounts are not implemented. The `using_platform` status records an explicit reset to the shared platform account. Reconnecting the clinic's own account first updates its configuration, then submits and verifies new credentials.
- Verification proves a credential is accepted. It does not place a test call; a real-provider canary remains a release step.
- Tenant-level spend limits and usage attribution are not implemented.
