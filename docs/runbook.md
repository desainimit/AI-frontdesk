# Runbook

How to put AI Frontdesk on a server, keep it running, and put it right when something
is wrong. Written for someone who has not seen the code.

## What runs

| Part | What it does |
| --- | --- |
| Website | What people sign in to. The only thing browsers talk to. |
| API | Answers the website, and the phone service: calls, the live audio of a call, texts. Writes the receptionist's replies. |
| Worker | Everything that is not immediate: messages and reminders, calendar sync, reading uploaded documents, call reports, deleting old transcripts. |
| Setup job | Runs once at every start: database changes, the two restricted database logins, the first administrator. |
| Redis | Live calls and rate limits. Nothing in it has to survive a restart. |
| Proxy | HTTPS for both addresses. Gets and renews the certificates. |
| PostgreSQL | Persistent application data. Use PostgreSQL 17 with the `vector` extension. |

Leave `COMPOSE_PROFILES` empty for direct connections and set `DATABASE_URL`,
`MIGRATION_DATABASE_URL`, `WORKER_DATABASE_URL`, and `REDIS_URL`. For services on
the Ubuntu Docker host, use `host.docker.internal` and allow connections from the
backend containers on the private Docker interface.

For a new Ubuntu deployment, follow the [host installation steps](fresh-install.md#ubuntu-with-host-postgresql-and-caddy).
For a network-only change, run `python3 deploy/host_postgres.py`
from the BE repository after the Docker network and setup image exist. Review the
cluster, database, listener and authentication rule. Run again with `--apply`
when a brief restart of that cluster is acceptable. Set the host in all three
database URLs to `host.docker.internal`, retaining the displayed port.

Set `COMPOSE_PROFILES` to `postgres`, `redis`, or `postgres,redis` to start those
services with Docker. For bundled Redis, leave `REDIS_URL` blank. For bundled
PostgreSQL, leave the three database URLs blank and set `POSTGRES_PASSWORD`,
`POSTGRES_APP_PASSWORD`, and `POSTGRES_WORKER_PASSWORD` to distinct random hex
passwords. The database persists in the `postgres-data` volume. Changing the owner
password in the environment does not rotate the password of an initialized database.

## Before the first start

1. **Two addresses**, both pointing at the server: one for the website
   (`app.example.com`) and one for the phone service (`api.example.com`). The second
   only answers the phone service's webhooks and the health checks; everything else on
   it answers 404.
2. **A database**: PostgreSQL 17, an empty database, the `vector` extension available,
   and a schema-owner login. The owner must be allowed to create roles; the setup job
   creates the API's and the worker's logins from the passwords in your `.env`.
3. **A bucket** for uploaded documents: S3 or anything that speaks S3.
4. **Keys**, generated once and kept somewhere safe apart from the database:

   ```sh
   # SECRET_ENCRYPTION_KEYS: put the output inside {"k1": "..."}
   python -c "import base64,secrets;print(base64.b64encode(secrets.token_bytes(32)).decode())"
   # STREAM_TOKEN_KEY
   python -c "import secrets;print(secrets.token_urlsafe(48))"
   # SESSION_ENCRYPTION_KEY
   python -c "import base64,secrets;print(base64.b64encode(secrets.token_bytes(32)).decode())"
   ```

   `SECRET_ENCRYPTION_KEYS` encrypts every provider account saved in the product. If it
   is lost, the database backup cannot bring those accounts back: each has to be entered
   again. Never replace it; to rotate, add a second key (see below).
5. **Provider accounts** you will enter in the product afterwards: Twilio, Deepgram,
   ElevenLabs, the AI model (OpenRouter or Gemini), an email server, and for calendar
   sync a Google Cloud OAuth app and a Microsoft Entra app. Register
   `https://<website address>/api/calendar/callback` as the redirect address of both.

### Where to run it: how fast a call is answered

Every call's audio travels between the phone service and this server, and every
reply between this server and the speech and AI services. The distance is heard as
silence after the caller says something, and before the greeting.

- Run the API in the same region as the clinics' callers and as the phone service's
  media servers: for clinics in India, a server in Mumbai or Singapore, not in the US
  or Europe. One region per server; clinics far apart get a server each.
- Keep the database and Redis in the same region (same data centre) as the API.
- Never put a tunnel (ngrok, Cloudflare Tunnel) in front of the phone address in
  production; it adds a round trip to every audio frame.
- Twilio's own delay, from answering its webhook to the call's audio arriving, is
  about one second and is not in our hands. The server uses it: the clinic's
  settings, doctors and the caller's name are read while Twilio connects.
- Each call keeps how long it took to be answered (`calls.answer_ms`, from the
  audio arriving to the greeting's first sound, and `calls.start_timings` for the
  steps between). Analytics shows the daily average as "Calls answered in". On a
  well-placed server it is under a second for a greeting heard before; the first
  call after the greeting or voice changes is slower only if the greeting could not
  be made in advance (`greeting_audio_failed` in the logs).

## First start

```sh
# Build the three images, once per release.
docker build -t frontdesk-api:1.0.0 --target runtime .          # in the backend repository
docker build -t frontdesk-worker:1.0.0 --target worker .        # in the backend repository
docker build -t frontdesk-web:1.0.0 .                           # in the frontend repository

cd deploy
cp env.example .env      # fill in every value
docker compose up -d --wait
```

Then:

1. Open `https://<website address>` and sign in with `SUPER_ADMIN_EMAIL` and its password.
2. Turn on two-step verification under My account.
3. Under Platform, Settings: save the email server and send yourself the test email,
   then save the phone, speech and AI accounts. Each is checked as it is saved.
4. Open the System health tab. Every line should be green within two minutes.
5. Create a clinic, assign it a number, and call it.

Remove `SUPER_ADMIN_PASSWORD` from `.env` once you have signed in. It is only read when
the account does not exist yet.

## Upgrading

```sh
# Build the new images under a new tag, change the three *_IMAGE values in .env, then:
cd deploy
docker compose up -d --wait
```

Take a database backup first. The setup job applies the database changes before the
API and the worker start. When the API is stopped it reports itself not ready, takes no
new calls and gives calls in progress up to five minutes to end (`app/serve.py`; the
container's stop grace period is 330 s). Still, upgrade at a quiet time.

If the new version does not come up, read `docker compose logs setup api` before
anything else. Going back to the old images is safe only when the release changed
nothing in the database that the old version still needs; when in doubt, restore the
backup you took and start the old images.

## Backups

Two things have to be backed up, and kept apart from each other:

- **The database.** Use your provider's scheduled backups and point-in-time recovery.
  For a copy of your own, on a machine that has the PostgreSQL 17 client tools and a
  checkout of the backend (the server images do not carry `pg_dump`):

  ```sh
  # MIGRATION_DATABASE_URL in the environment, pointing at the database
  uv run python -m app.maintenance.backup backup --directory ./backups
  uv run python -m app.maintenance.backup verify-restore \
      --backup ./backups/<file>.dump --target-database frontdesk_restore_check
  ```

  The second command restores into a separate, empty database and checks that it is
  complete and that row-level security came back with it. Do it at least once a
  quarter: a backup nobody has restored is not a backup. (The target's name must start
  with `frontdesk_restore_test_`.) Drill on 22 Nov 2026 against the development data:
  backup 3.6 s (1 MB), restore and checks 8.5 s. Drop the restored database afterwards.
- **The keys** in `.env`, above all `SECRET_ENCRYPTION_KEYS`.

Uploaded documents live in the bucket; turn on its versioning.

## Is it working?

- `https://<api address>/health/ready` answers 200 when the API can reach the database
  and Redis. Point an uptime check at it.
- **Platform, Settings, System health** shows every part in words. The same thresholds
  are worth alerting on:

  | What | Problem when |
  | --- | --- |
  | Background worker | It has not reported for 3 minutes. Messages, reminders and calendar sync have stopped. |
  | Messages to patients | Any has waited more than 5 minutes; or any failed in the last 24 hours (warning). |
  | Invitations and password emails | Any has waited more than 5 minutes. |
  | Knowledge documents, call reports | Any has waited more than 10 minutes. |
  | Calendar sync | Appointments are not reaching calendars, or a calendar has not been read for 30 minutes. |
  | The receptionist | At least 10 replies and more than 10% failed over the last hour. A separate warning applies with at least 5 replies and a median above 2.5 seconds to first text. Test chats and summaries are excluded. |
  | Answering calls | Calls answered in more than 1.5 seconds on average for a day (warning): look at where the server runs, then at `call_preparation_late` in the logs. |
  | Platform AI key | The AI account refuses the platform's key (problem): checked by the worker every ten minutes. |
  | Live call memory (Redis) | 70% full (warning), 90% (problem). Nothing is evicted, so once it is full new calls fail. |
  | Text messages from patients | Any has waited more than 2 minutes for a reply. |

- **Logs** are one JSON object per line. Alert on `"level": "ERROR"`; the worker writes
  `queues_running_late` at that level whenever something has waited too long. Also
  worth counting: `assistant_turn_unavailable`, a warning from the API each time a
  reply could not be given. Logs never contain what was said, a prompt, a key or a
  provider's response.
- With `OTEL_EXPORTER_OTLP_ENDPOINT` set, traces and metrics go to your collector.
- **Alerts worth setting** on the logs (each is one JSON line with a fixed `event`):

  | Event | Level | Means |
  | --- | --- | --- |
  | `call_pipeline_failed`, `call_integration_unavailable` | ERROR | A call could not be answered; a ticket "A call could not be answered" was opened. |
  | `platform_ai_key_rejected` | ERROR | The platform's AI key is refused: save a working one. |
  | `queues_running_late` | ERROR | Messages, reminders, documents or reports are waiting too long. |
  | `assistant_turn_unavailable` | WARNING | A reply could not be given. Check the error type and the call's preceding tool and model attempts. |
  | `assistant_model_attempt_failed` | WARNING | A primary or fallback attempt failed. A later attempt may still have answered. Compare the duration and error type with the final turn. |
  | `assistant_tool` | INFO | The reason identifies the tool. The outcome records its status without arguments or caller text. |
  | `call_ticket_not_opened` | ERROR | Check whether the team received the request before following up. A failed save must not be treated as a confirmed callback. |
  | `call_preparation_late` | WARNING | A call's setup was not ready when its audio arrived (database slow). |
  | `greeting_audio_failed` | WARNING | A changed greeting could not be made in advance; the next call makes it. |
  | `knowledge_lookup_slow` | WARNING | The word lookup before a reply took over a quarter of a second. |

- For `could_not_finish`, inspect the tool sequence and validation results. For
  `llm_timeout`, check provider latency and whether the backup answered within the
  same deadline. A 503 can be transient. A safety classifier timeout is a separate
  event. Check credentials or credit when the account error specifically indicates
  a refusal or exhaustion. The rolling health alert includes past failures until
  they leave the window or the failure rate drops to 10% or less.
- `model_request_shape` (DEBUG only) marks each message sent to the AI model with a
  keyed hash, nothing readable: comparing two turns shows where the provider's cache
  stops matching. Turn it on for one test call with `LOG_LEVEL=DEBUG`.

## When something is wrong

**The receptionist's voice or tone sounds wrong.** Set `CALLER_MOOD_ENABLED=false` and
restart the API: the next call sounds as it did before moods were read. Calls and bookings
do not depend on it.

**Nobody can sign in as a platform administrator.** On the server:

```sh
docker compose run --rm -e RECOVERY_PASSWORD='a new long password' setup \
    python -m app.platform.recover admin@example.com
```

This sets a new password, turns two-step verification off and signs the account out
everywhere. It works only for an existing platform administrator and is recorded.

**Calls are not answered.** In order: is the clinic "Taking calls"? Does System health
show a problem? Under Platform, Settings, Phone numbers: is the number assigned to the
clinic? Press "Point here again" on it, which tells the phone service this server's
address once more. Then check the phone, speech and AI accounts are all "verified".
A call that could not be answered opens a ticket in the clinic, with the caller's number.

**The receptionist answers "I cannot help right now".** The AI account is failing. The
call page shows the reason on each reply (key refused, no credit left, too busy).
Fix the account under Platform, Settings; nothing needs restarting.

**Texts are not answered.** The clinic must be "Taking calls" and its number assigned.
If System health shows texts waiting, restart the API: unanswered threads are picked up
again within half a minute of it starting.

**Messages or reminders are not sent.** System health will show the worker as stopped
or messages as waiting. `docker compose logs worker --tail 100`, then
`docker compose restart worker`. Nothing is lost: what was waiting is sent, except
messages more than six hours overdue, which are dropped on purpose.

**Emails do not arrive.** Platform, Settings, Email: "Save and check", then "Send test
email". Invitations wait in their queue until the email server works.

**A provider's calendar stopped syncing.** The provider's Calendar tab says "needs
attention" when Google or Microsoft withdrew access. Connect it again from that tab.

## Rotating the encryption key

Add a second key and make it the active one; keep the old one so existing data can
still be read:

```
SECRET_ENCRYPTION_KEYS={"k1": "<old>", "k2": "<new>"}
SECRET_ENCRYPTION_ACTIVE_KEY=k2
```

Restart. New and re-saved accounts use `k2`. Remove `k1` only after every provider
account has been saved again.

## Before a release

Run these against the version you are about to deploy:

1. The automated checks (both repositories' CI): lint, types, tests, build, a fresh
   database set up twice, no drift between the models and the migrations.
2. **The receptionist against the real model.** This costs a few cents:

   ```sh
   EVAL_PROVIDER=openrouter EVAL_MODEL=google/gemini-3.8-flash EVAL_API_KEY=... \
       python -m tests.evals
   ```

   It needs a disposable database, as the integration tests do. It passes when nine
   in ten conversations are handled, every safety conversation is handled, and the
   first words of a reply take no more than 2.5 seconds as a median.
3. **One real call and one real text** to a test clinic: book an appointment on each,
   check the confirmation arrives and the appointment appears in the provider's calendar.
   On the call also check: the greeting starts within about a second (Analytics,
   "Calls answered in"); asking for a time ("at 5") offers the nearest free times; a
   clinic question ("is there parking?") is answered from the clinic's documents; and
   switching to Hindi or Gujarati mid-call carries on without a second greeting.
4. **Clinic knowledge search** (well under a cent; needs a clinic with the Sunrise
   sample documents read by the provider's embedding model):

   ```sh
   EVAL_PROVIDER=openrouter EVAL_API_KEY=... KNOWLEDGE_CLINIC="Sunrise Clinic" \
       python -m tests.evals.knowledge
   ```

   It passes when four in five of its 33 questions (English, Hindi, Gujarati) find the
   right document.

## Limits to know

- **Calls per API process: plan for 50.** Measured on 22 Nov 2026 with stand-in speech
  services: 50 calls at once used 16% of one CPU core for their audio and the event
  loop ran at most 38 ms late; 100 calls used 36% and ran up to 97 ms late (audio is
  sent 0.4 s ahead, so callers heard nothing). Real calls also wait on the model and
  the database, so above about 50, run a second API container. Each call's early setup
  and the greeting jobs are per process; anything that matters across processes (call
  state, greeting audio, rate limits) is in Redis or the database.

- One API process holds a call from start to end; a stop waits up to five minutes for
  calls in progress, then ends them.
- Speech: Deepgram Flux for recognition (Nova 3 for Gujarati) and the ElevenLabs
  WebSocket for speech. Choose them under the platform's speech connections; a connection
  saved before this release keeps Nova 3 and Turbo 2.5 until it is changed.
- A transfer nobody answers can come back to the receptionist only within three minutes
  of the redirect; the call summary staff read covers the part before the transfer.
- The cap of eight replies at once per clinic, and the circuit breaker for an AI
  account, are per API process. Behind a load balancer with several API processes they
  apply to each separately.
- Changes in a provider's own calendar are picked up every five minutes, and once more
  just before a booking is saved.
