# Twilio and Telnyx

## Rollout and switching

1. Run the existing `python -m app.setup` job before updating the API and workers. Migration `0039_telnyx` defaults existing lines, calls and queued messages to Twilio. The setup job provisions the API and worker roles, including column-level updates for usage reconciliation. Leave the existing Twilio account, URLs and numbers in place. Wait for all replicas to support Telnyx before enabling a line.
2. Keep the existing HTTPS origin in `TELEPHONY_PUBLIC_BASE_URL`. Forward HTTPS POST bodies unchanged and allow WebSocket upgrades. Keep clocks synchronized. Use the existing encryption and stream keys. Enter carrier credentials only in settings.
3. Under **AI models and accounts → Phone service**, choose **Twilio** or **Telnyx** and select **Set up** or **Change**. For a business account, open its **Provider accounts** section in admin. Business users with integration management permission can also use **Integrations → Phone and text messages** to connect, check and bind their own account. Each provider saves its own credentials. Enter the Telnyx user UUID (TeXML AccountSid), numeric TeXML application ID as a string, messaging profile UUID, API v2 key and Base64 Ed25519 public key from the same account. Verification reads calls, the active application and enabled profile. A signed callback is still needed to prove the public key.
4. Configure the application and profile below. Under **Phone numbers**, select the carrier and assign an active number, or search and approve its monthly and upfront quote. A pending or uncertain order must be checked in Telnyx before retrying. Complete any regulatory requirements there. For a clinic-owned line, bind the verified number and associate it with that application and profile in Telnyx.
5. Choosing an account to edit does not change routing. Open **Phone** in the business workspace to choose the main number. The first active line becomes the main number automatically. If that line is disconnected, the oldest remaining active number becomes the main number. Location and staff lines still take precedence. Both providers can receive calls and texts on their own lines. Replies use the conversation line. Existing calls, transfers and queued sends keep their original carrier. Switch back by changing the main line. Keep the old connection and line active until traffic drains. Disconnecting or releasing a line is a separate operation.

Message logs include the carrier, channel (SMS or WhatsApp) and delivery status for texts. Email has no carrier. A Twilio Messaging Service SID applies only to Twilio SMS. Telnyx uses the messaging profile on its own account.

Do not downgrade over Telnyx data. Preserve the migration and history when switching back to Twilio.

## Telnyx trial checks

On a [trial account](https://developers.telnyx.com/docs/account-setup/using-trial-account), call the assigned line from the mobile listed in Verified Numbers. Telnyx can reject other callers with [486 Busy Here D61](https://support.telnyx.com/en/articles/4409457-telnyx-sip-response-codes) before the call reaches the application.

[Number search](https://developers.telnyx.com/docs/numbers/phone-numbers/number-search) requests both voice and SMS. Telnyx masks some results on trial accounts. Only complete numbers with both features and a valid price are offered for purchase. For a 503, look up the request ID in the API logs. The `telnyx_number_search_failed` event includes the exception type and, for HTTP failures, the provider status.

## Callback contract

Use the public origin plus the paths below. For shared Telnyx resources, the platform checks the URLs before associating numbers and does not overwrite application or profile settings shared with other lines.

| Resource | Method and path | Expected behavior |
| --- | --- | --- |
| TeXML application Voice URL | POST `/webhooks/v1/telnyx/incoming` | URL-encoded form. Returns TeXML for inbound PCMU audio at 8 kHz and bidirectional RTP. |
| Application status callback | POST `/webhooks/v1/telnyx/status` | URL-encoded call status and duration. A reported stream failure can accompany a completed call. |
| Messaging profile, webhook v2 | POST `/webhooks/v1/telnyx/sms` | JSON `message.received`. Text only, including WhatsApp replies on enabled numbers. |
| Generated call paths under `/webhooks/v1/telnyx/{tenant_id}/{call_id}` | WSS `/media`, `/resume` and POST `/status`, `/whisper`, `/transfer-result` | Per-call stream, notices, staff greeting and dial outcome. |
| Per-send callback | POST `/webhooks/v1/telnyx/{tenant_id}/messages/{message_id}/status` | JSON `message.sent` and `message.finalized`. Reports cannot roll back a final delivery. |

Telnyx uses Bearer authentication for requests and Ed25519 verification of the timestamp, a pipe and the exact raw body or WSS URL. Signed requests outside five minutes are rejected. Preserve both `telnyx-timestamp` and `telnyx-signature-ed25519`. Twilio retains its existing `/webhooks/v1/twilio` routes, SDK signature checks and stream tokens.

## Management API

- `PUT /api/v1/platform/connections/telephony_telnyx` takes provider `telnyx`, `account_identifier`, `config` with the two IDs and `secrets` with both keys. Twilio keeps purpose `telephony`. Clinic connections use [versioned credentials](tenant-integrations.md) with purpose `telephony` and slot `telnyx` or `primary` for Twilio.
- `GET /api/v1/platform/phone-numbers` and `/available` accept query `provider=telnyx`. POST assignment and `/purchase` accept `provider` in the body. Omission means Twilio. Send the quoted `monthly_price`, `upfront_cost`, `currency` and `country` for Telnyx. A price change or pending order returns 409. Workspace creation accepts `phone_provider`.
- `GET /api/v1/tenants/current/phone-numbers` reports `telephony_provider`. PATCH the line at `/phone-numbers/{number_id}` with its intended assignment and `is_main`. Existing permissions apply.

## Provider differences and release checks

- [TeXML instructions](https://developers.telnyx.com/docs/voice/programmable-voice/texml-instruction-fetching) must use POST. [Stream](https://developers.telnyx.com/docs/voice/programmable-voice/texml-verbs/stream) and [WebSocket](https://developers.telnyx.com/docs/voice/programmable-voice/media-streaming) events use Telnyx stream IDs and audio chunks. [Call updates](https://developers.telnyx.com/api-reference/texml-rest-commands/update-call) send TeXML for handoff and hangup. The existing product stores post-call transcripts and has no carrier recording or standalone outbound dial workflow.
- [SMS](https://developers.telnyx.com/api-reference/messages/send-a-message) and [WhatsApp](https://developers.telnyx.com/api-reference/whatsapp-messaging/send-a-whatsapp-message) use separate APIs with a stable per-message idempotency key. Temporary failures and throttling use the worker retry policy. [WhatsApp](https://developers.telnyx.com/docs/messaging/whatsapp/quickstart) requires an enabled business sender and an open reply window. Twilio Messaging Service SIDs remain Twilio-only.
- [Number inventory](https://developers.telnyx.com/api-reference/phone-number-configurations/list-phone-numbers) is bounded to 20 pages of 100 per lookup. [Number orders](https://developers.telnyx.com/api-reference/phone-number-orders/create-a-number-order) can remain pending. [Call costs](https://developers.telnyx.com/api-reference/texml-rest-commands/fetch-a-call) require account-level cost reporting. Message prices come from signed reports or [message retrieval](https://developers.telnyx.com/api-reference/messages/retrieve-a-message). Unknown charges, including separate stream and rental rates, stay unpriced.
- Before rollout use dedicated test numbers to confirm signatures, two-way audio, interruption, answered and unanswered transfers, hangup, SMS and WhatsApp delivery, duplicate reports and costs. Change the main line during a call and verify its original stream and pending messages finish normally. Never use patient data for these checks.
