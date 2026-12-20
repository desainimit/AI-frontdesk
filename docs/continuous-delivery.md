# Voxteron CI and coordinated deployment

**One release starts in the frontend repository.** After both `master` builds pass,
choose **Actions → Deploy Voxteron → Run workflow → master → Run workflow**.
Do this for backend-only updates too. That click approves both current master
revisions. Pushes and pull requests run checks automatically and cannot start a
production deployment through these workflows.

Use this guide for the existing Ubuntu ARM64 installation in
`/srv/apps/voxteron` with host Caddy, PostgreSQL on 5432, Redis, S3 and the
`./dc` wrapper. Resolve any unfinished manual update first. Plan a maintenance
window and drain calls before approval. The five services stop for the database
backup and migration. Keep an independent, tested database backup and protected
copies of the encryption keys before the first run.

## 1. Configure GitHub

Keep `master` as the default branch in both repositories. Review and merge the
backend changes first, then the frontend. Review workflow, Dockerfile, migration
and deployment changes as privileged code. Protect both master branches with
reviewed pull requests and successful checks. Restrict write access to trusted
maintainers who can authorize releases.

| Repository | Automatic checks |
| --- | --- |
| `desainimit/AI-frontdesk` | `backend-ci` runs validation, a disposable Compose smoke test and the release script tests. Validation includes PostgreSQL, Redis, two setup runs and an Alembic drift check. |
| `desainimit/AI-Frontdesk-FE` | `frontend-ci` verifies generated types, tokens, contrast, lint, unit tests, type checks and the three production builds. The Playwright browser suites run locally on demand. |

Require the PR checks that run on each PR. The paired job runs on trusted master
pushes, manual frontend CI runs on master and again during release. It uses
disposable data and Mailpit to check the
API snapshot, catalogs, sign-in, settings, invitations, booking and email.
For a change spanning both repos, merge the matching backend first. If frontend
master was tested against an older incompatible backend, rerun its failed push
workflow after merging the backend.

In the **frontend** repository open **Settings → Secrets and variables → Actions**.

| Kind | Name | Value |
| --- | --- | --- |
| Repository variable | `BACKEND_REPOSITORY` | `desainimit/AI-frontdesk` |
| Repository secret | `BACKEND_TOKEN` | Expiring fine-grained GitHub token restricted to that backend repository with **Contents** and **Actions** read-only. Rotate before expiry. |

Create a [GitHub environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
named **production** in the frontend repository. Allow deployments from the
**branch** `master` only. Do not add a second reviewer gate for the single-click
flow. Keep the SSH secrets scoped to this environment. If your plan cannot
enforce that environment restriction, leave deployment disabled until it can.
The backend repository needs no SSH key or cross-repository token.

## 2. Prepare the existing host once

Use your usual trusted administrator session. These checks need a clean
`master` checkout in each folder, existing read-only GitHub deploy keys, and
a working Docker Compose installation. Leave `BE/.env` and `FE/.env` private
and ignored. Clear the initial `SUPER_ADMIN_EMAIL` and `SUPER_ADMIN_PASSWORD`
values after first installation. The three database URLs must all point to
`host.docker.internal:5432/voxteron`, the database backed up by the host.
Keep the three image settings
`BACKEND_IMAGE`, `WORKER_IMAGE` and `WEB_IMAGE` exactly once each in `BE/.env`.
Keep Compose profiles empty.

```bash
cd /srv/apps/voxteron
./dc ps -a
./dc config --services
git -C BE status --short --branch
git -C FE status --short --branch
df -h . "$HOME" /var/lib/docker
docker system df
pg_restore --version
sudo -n -u postgres -- /usr/bin/pg_dump -w -p 5432 -d voxteron \
  --schema-only --table=public.alembic_version --lock-wait-timeout=5s >/dev/null

```

Expect only `admin api app setup web worker`. The wrapper must continue to use
project `voxteron`, both environment files, `BE/deploy/docker-compose.yml`,
`BE/deploy/compose.host-caddy.yml` and `production.yml`, in that order.
The host needs `flock`, Docker support for ARM64 manifest inspection, and a
compatible PostgreSQL client. Verify that **both** the schema check above and
the exact full dump command in `deploy/release.sh` are permitted without
a password. Use a trusted admin to grant only those commands if needed.
Do not put a sudo password or the Oracle login key in GitHub. A failed
`sudo -v` prompt can be cancelled with Ctrl+C. This workflow uses `sudo -n`
on the specific commands.

After the changes reach both master branches, install the reviewed backend
script **outside** the Git checkout. Repeat this step whenever the script
changes. The release refuses a different installed copy.

```bash
(
  set -euo pipefail
  umask 077
  cd /srv/apps/voxteron
  git -C BE fetch --no-tags origin refs/heads/master
  git -C BE rev-parse FETCH_HEAD
  candidate=$(mktemp "$HOME/voxteron-release.XXXXXXXX")
  git -C BE show FETCH_HEAD:deploy/release.sh > "$candidate"
  bash -n "$candidate"
  less "$candidate"
  read -r -p 'Type install after verifying the commit and script: ' answer
  test "$answer" = install
  install -m 700 "$candidate" /srv/apps/voxteron/release.sh
)
```

The tracked frontend Dockerfile now copies every zone's public assets. If
`production.yml` contains `dockerfile: ../Dockerfile.web`, back up the overlay
and remove **only that line**. Preserve all other overrides, including
`services.web.build.args.SITE_INDEXABLE: "true"`. Keep `Dockerfile.web` for
manual recovery. These commands leave running containers alone.

```bash
cd /srv/apps/voxteron
overlay_backup=$(mktemp "$HOME/voxteron-overlay.XXXXXXXX")
cp production.yml "$overlay_backup" && nano production.yml
./dc config --quiet
```

## 3. Authorize one restricted SSH command

On your trusted Windows workstation create a unique key for GitHub Actions.
Use a new filename if this one already exists. Leave the passphrase empty for
noninteractive SSH and protect the private file.

```powershell
ssh-keygen -t ed25519 -C voxteron-actions -f "$HOME\.ssh\voxteron_actions"
Get-Content -LiteralPath "$HOME\.ssh\voxteron_actions.pub"
```

On the VPS as `ubuntu`, append the public line to `~/.ssh/authorized_keys`
with the following prefix on **the same line**, followed by a space and the
complete `ssh-ed25519 …` public key. Keep the existing administrator entries.
Do not add an unrestricted copy.

```text
restrict,command="/bin/bash /srv/apps/voxteron/release.sh"
```

Keep `~/.ssh` mode 700 and `authorized_keys` mode 600. SSH must be reachable
from your runner. Use a trusted console to verify the host fingerprint and
produce the known-hosts line. Replace the sample host with the exact address
the runner uses.

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
read -r -p 'Verified VPS IP or SSH hostname: ' host
awk -v host="$host" '{print host, $1, $2}' /etc/ssh/ssh_host_ed25519_key.pub
```

In the frontend **production environment**, configure these values.

| Kind | Name | Value |
| --- | --- | --- |
| Variable | `VOXTERON_HOST` | Verified VPS IP or direct SSH hostname on port 22, without `ubuntu@` |
| Secret | `VOXTERON_KNOWN_HOSTS` | Complete verified host line from the console |
| Secret | `VOXTERON_DEPLOY_KEY` | Complete private key, including both OpenSSH boundary lines |

Keep application credentials, database URLs and the server's GitHub keys on
the host. To revoke deploy access, remove just the restricted public key
entry and delete the corresponding environment secret.

### If the runner cannot load the key

For `Load key ... error in libcrypto` or `Cannot load VOXTERON_DEPLOY_KEY`,
check the dedicated deployment key on the trusted workstation. This PowerShell
command discards the public output and makes no network connection.

```powershell
ssh-keygen -y -P '' -f "$HOME\.ssh\voxteron_actions" > $null
if ($LASTEXITCODE -ne 0) { throw 'Check the deployment key file and passphrase.' }
```

If the check passes, open **Frontend → Settings → Environments → production**
and update **VOXTERON_DEPLOY_KEY** under **Environment secrets**. Use the full
multiline contents of `voxteron_actions`, including the BEGIN and END lines.
Keep the file private. The `.pub` file belongs on the VPS. Never upload your
Oracle login key. Start a new **Deploy Voxteron** run on `master` when ready.

If the key loads but SSH still reports `Permission denied (publickey)`, verify
that the matching public key is on the restricted line for `ubuntu` above.

## 4. Release and verify

1. Review both master heads, migration compatibility, environment changes and
   available disk space. Wait for CI to pass on both current master commits.
   If a commit has no run, open **Actions → frontend-ci** or **Actions → backend-ci**
   in that repository and select **Run workflow → master**. This runs the same
   checks without deploying. Re-running an old commit only tests that old commit.
   The release checks the newest push or manual CI run for each exact master SHA.
2. Start **Deploy Voxteron** on frontend **master** during maintenance. The
   [manual workflow](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_dispatch)
   checks [both workflow runs](https://docs.github.com/en/rest/actions/workflow-runs)
   for those exact commits. It repeats the paired test before accessing SSH.
3. Record the two SHAs and the printed `/home/ubuntu/voxteron-XXXXXXXX`
   recovery path. The VPS serializes releases, verifies the master heads,
   saves five ARM64 images and configuration, fast-forwards each checkout,
   and builds while old containers serve traffic. It checks the web image for
   the home and contact artwork, tests database and Redis access and rechecks both revisions
   before stopping services. If master moved, review the new pair and start
   a fresh run.
4. The host lists a custom-format PostgreSQL archive before setup, verifies
   Alembic heads, starts the tested revisions without rebuilding and checks
   the worker, API, site, artwork, signed-out redirects and public readiness.
   Archive listing alone does not prove restorability. Keep testing restores
   separately. Avoid cancelling a running release.
5. Check `./dc ps -a`, sign in to the panels, verify System health and the
   public site, and clear cached HTML if your CDN caches it. Reopen traffic
   once verified. Keep backups and old images for the recovery window.
   Each run needs disk space for its private archive, build cache and images.

## Recovery

Use a trusted session to inspect the printed recovery directory. Its log,
environment copies and dump are sensitive. Never upload them to Actions.
If the terminal closed, use the path from Actions to set `save` again.
Check the lock and live containers before retrying any command.

```bash
cd /srv/apps/voxteron
read -r -p 'Recovery directory printed by Actions: ' save
ls -la "$save"
./dc ps -a
less "$save/release.log"
```

- **Before migration**, build failures restore image references and `BE/.env`.
  A failed stop or dump also attempts to restart the same containers by ID.
  Confirm readiness. A host crash or forced termination can interrupt recovery.
- **From migration onward**, assume database or role changes may have committed.
  Pause traffic, inspect the schema and grants, and prefer a forward fix.
  Never automatically downgrade or overwrite a live database. Restore to a
  separate database for validation and reconcile later writes before an
  approved switch.
- **Only after confirming the old code is compatible**, use the original
  recovery path and the following block to restore images. It refuses changes
  to the Compose definitions or host configuration. Review differences
  manually if it stops. Both checkouts stay on master.

```bash
(
  set -euo pipefail
  cd /srv/apps/voxteron
  exec 9>.release.lock
  flock -n 9
  test -f "$save/images-saved"
  test -s "$save/BE.env"
  cmp "$save/FE.env" FE/.env
  cmp "$save/dc" dc
  cmp "$save/production.yml" production.yml
  git -C BE diff --exit-code --quiet "$(cat "$save/BE.commit")" HEAD -- \
    deploy/docker-compose.yml deploy/compose.host-caddy.yml deploy/postgres.yml
  for service in api worker web app admin; do
    backup="voxteron-$service:${save##*/}"
    test -s "$save/$service.ref"
    digest=$(docker image inspect --platform linux/arm64 -f '{{.Id}}' "$backup")
    test "$digest" = "$(cat "$save/$service.digest")"
  done
  for service in api worker web app admin; do
    docker image tag "voxteron-$service:${save##*/}" "$(cat "$save/$service.ref")"
  done
  install -m 600 "$save/BE.env" BE/.env
  ./dc config --quiet
  ./dc up -d --no-deps --no-build --pull never --wait --wait-timeout 300 api worker web app admin
  ./dc ps -a
  curl -fsS --max-time 10 http://127.0.0.1:8181/health/ready
)
```

Repeat the panel and public site checks. Record which images are actually
running with `./dc images` before another release. Keep host Caddy, PostgreSQL,
Redis, S3 and volumes intact throughout recovery.
