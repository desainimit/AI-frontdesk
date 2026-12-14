# Fresh database setup

## Ubuntu with host PostgreSQL and Caddy

Check out sibling repositories at `/home/applications/receptra/BE` and
`/home/applications/receptra/FE`. Use Docker Compose v2, Python 3.10 or newer,
Ubuntu's `postgresql-common` tools, and a login with Docker and sudo access.
The target database and its owner login must already exist on the Ubuntu cluster.

On a **new** installation, generate private environment files:

```bash
cd /home/applications/receptra/BE
python3 deploy/init_host_env.py
```

On an existing installation, keep both environment files, including all encryption
keys. For the RecePtra host, the expected settings in `BE/.env` are:

| Setting | Value to configure |
|---|---|
| `MIGRATION_DATABASE_URL` | Database owner `receptra` and its existing password |
| `DATABASE_URL` | Restricted API login `receptra_app` |
| `WORKER_DATABASE_URL` | Restricted worker login `receptra_worker` |
| All three database addresses | `host.docker.internal:5433/receptra-db` |
| `REDIS_URL` | An endpoint reachable from containers, or leave empty with `COMPOSE_PROFILES=redis` |
| `KNOWLEDGE_S3_BUCKET` | Existing bucket, region and credentials or instance role as appropriate |
| `SUPER_ADMIN_EMAIL`, `SUPER_ADMIN_PASSWORD` | First administrator credentials |

URL-encode database passwords. For existing roles use their current passwords. The
generator creates separate passwords for new runtime roles, a Base64 encryption
keyring, a stream signing key and a frontend session key. Back up the environment
files securely. Keep database settings only in `BE/.env`; Compose also reads `FE/.env`
and exported shell variables take precedence.

After configuring the environment, run:

```bash
python3 deploy/host_postgres.py --install
```

This command checks the actual database owner, builds the images, validates backend
settings, prepares the two restricted logins and enables `vector` and `btree_gist`.
If the vector package is missing it uses apt to install the package for the selected
PostgreSQL major version. The package must be available from the configured Ubuntu
or PostgreSQL apt repositories. Existing role passwords are preserved. The helper
grants schema creation to the owner, configures private Docker access, and restarts
only the selected PostgreSQL cluster if its listener changes. Schedule that first
run when other clients of the same cluster can briefly disconnect. It tests all
three connections inside Docker before running the migration job and starting the stack.

The Ubuntu Caddy service must load `deploy/receptra.caddy` for the public site.
Install or import it once, validate the main Caddyfile and reload Caddy. After startup:

```bash
curl -fsS http://127.0.0.1:8181/health/ready
curl -fsS https://receptra.veltronyx.com/health/ready
```

## Application setup job

Run `python -m app.setup` as the one-shot deployment job before
starting the API or the worker. It applies every migration, provisions and verifies
the restricted API and worker logins, and creates the first Super Admin from
operator-supplied credentials. The same command can run again without resetting
passwords or tenant settings. Compose and backend CI use this path; CI runs it twice
against an empty PostgreSQL service.

Required infrastructure configuration:

- `MIGRATION_DATABASE_URL`: schema owner, available only to the deployment job.
- `DATABASE_URL`: separate API login in the same database.
- `WORKER_DATABASE_URL`: separate worker login.
- `REDIS_URL`: the configured Redis or Valkey endpoint.
- `SUPER_ADMIN_EMAIL`, `SUPER_ADMIN_PASSWORD`, and optionally `SUPER_ADMIN_NAME`:
  bootstrap identity. There is no shared default password. Existing identities
  are never promoted, re-enabled or assigned a replacement password by rerunning setup.

Encryption keys and public origins come from the deployment environment. Provider
accounts (phone, speech, AI model, email) are saved afterwards by a platform
administrator in the product; setup does not invent secrets or mark anything verified.
The migrations create the single `platform_settings` row with the product starting
values.

## What a new clinic starts with

Creating a clinic saves, in one transaction: the workspace, the pending owner, the first
location, four roles, its settings and two appointment types. Nothing has to be opened
or published before it works. The details are in [clinic settings and default
data](settings.md).
