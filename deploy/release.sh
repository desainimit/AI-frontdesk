#!/bin/bash
# Install a reviewed copy outside the checkout as an SSH forced command.
set -euo pipefail
umask 077
[[ ${SSH_ORIGINAL_COMMAND:-} =~ ^release\ ([0-9a-f]{40})\ ([0-9a-f]{40})$ ]] || exit 64
be=${BASH_REMATCH[1]}
fe=${BASH_REMATCH[2]}
cd "$(dirname "$0")"
exec 9>.release.lock
flock -n 9 || { echo "Another deployment is running."; exit 1; }

unset COMPOSE_PROFILES BACKEND_IMAGE WORKER_IMAGE WEB_IMAGE FE_DIR FE_ENV_NAME
unset APP_DOMAIN API_DOMAIN APP_ORIGIN SUPER_ADMIN_EMAIL SUPER_ADMIN_PASSWORD
export GIT_TERMINAL_PROMPT=0
services=(api worker web app admin)
containers=()
save=$(mktemp -d "$HOME/voxteron-XXXXXXXX")
echo "Recovery directory $save"
exec 3>&1 >>"$save/release.log" 2>&1

stage=preflight
progress() {
  stage=$1
  echo "$stage" >&3
  echo "$stage"
}

finish() {
  local status=$?
  trap - EXIT
  if (( status == 0 )); then return; fi
  # Recovery must still run if the SSH connection vanished.
  trap '' HUP PIPE
  echo "Release failed during $stage. Check $save/release.log privately." >&3 || true
  case "$stage" in
    building|backup)
      if [[ $stage == backup ]]; then
        docker container start "${containers[@]}" || echo 'Verify previous containers immediately.'
      fi
      for service in "${services[@]}"; do
        docker image tag "voxteron-$service:${save##*/}" "$(cat "$save/$service.ref")"
      done
      install -m 600 "$save/BE.env" BE/.env
      ;;
    migration|startup)
      echo 'Migration may have committed. Check database and grants before recovery.' >&3 ;;
  esac
  exit "$status"
}
trap finish EXIT
trap 'exit 1' HUP INT TERM

check_master() {
  local repo=$1 target=$2 changes
  test "$(git -C "$repo" branch --show-current)" = master
  changes=$(git -C "$repo" status --porcelain)
  test -z "$changes"
  git -C "$repo" check-ignore -q .env
  git -C "$repo" fetch --no-tags origin refs/heads/master
  test "$(git -C "$repo" rev-parse FETCH_HEAD)" = "$target"
  git -C "$repo" merge-base --is-ancestor HEAD "$target"
}

arm64_digest() {
  docker image inspect --platform linux/arm64 -f '{{.Id}}' "$1"
}

check_master BE "$be"
check_master FE "$fe"
git -C BE show "$be:deploy/release.sh" | cmp -s - "$0" || {
  echo "Review and install the release script from the approved backend revision."
  exit 1
}
if grep -q 'Dockerfile.web' production.yml; then
  echo "Remove the old Dockerfile.web override per docs/continuous-delivery.md"
  exit 1
fi
test "$(./dc config --services | LC_ALL=C sort | paste -sd' ' -)" = 'admin api app setup web worker'
sudo -n -u postgres -- /usr/bin/pg_dump -w -p 5432 -d voxteron --schema-only --table=public.alembic_version --lock-wait-timeout=5s >/dev/null
curl -fsS --max-time 10 http://127.0.0.1:8181/health/ready >/dev/null

progress snapshots
printf '%s\n' "$be" > "$save/BE.target"
printf '%s\n' "$fe" > "$save/FE.target"
for repo in BE FE; do
  git -C "$repo" rev-parse HEAD > "$save/$repo.commit"
  cp "$repo/.env" "$save/$repo.env"
done
cp dc production.yml "$save/"
if [[ -f Dockerfile.web ]]; then cp Dockerfile.web "$save/"; fi
for service in "${services[@]}"; do
  container=$(./dc ps -q "$service")
  containers+=("$container")
  ref=$(docker container inspect -f '{{.Config.Image}}' "$container")
  running=$(docker container inspect -f '{{.ImageManifestDescriptor.Digest}}' "$container")
  [[ $running =~ ^sha256:[0-9a-f]{64}$ ]]
  source_image=$ref
  if [[ $(arm64_digest "$ref") != "$running" ]]; then
    source_image=$(docker container inspect -f '{{.Image}}' "$container")
    test "$(arm64_digest "$source_image")" = "$running"
  fi
  backup="voxteron-$service:${save##*/}"
  docker image tag "$source_image" "$backup"
  test "$(arm64_digest "$backup")" = "$running"
  printf '%s\n' "$ref" > "$save/$service.ref"
  printf '%s\n' "$running" > "$save/$service.digest"
done
touch "$save/images-saved"

progress checkout
git -C BE merge --ff-only --no-overwrite-ignore "$be"
git -C FE merge --ff-only --no-overwrite-ignore "$fe"
for key in BACKEND_IMAGE WORKER_IMAGE WEB_IMAGE; do
  test "$(grep -c "^$key=" BE/.env)" = 1
done
progress building
sed -i -e "s|^BACKEND_IMAGE=.*|BACKEND_IMAGE=voxteron-api:${be:0:12}|" \
       -e "s|^WORKER_IMAGE=.*|WORKER_IMAGE=voxteron-worker:${be:0:12}|" \
       -e "s|^WEB_IMAGE=.*|WEB_IMAGE=voxteron-web:${fe:0:12}|" BE/.env
test "$(./dc config --services | LC_ALL=C sort | paste -sd' ' -)" = 'admin api app setup web worker'
for service in setup worker web app admin; do
  ./dc build "$service"
done
# A successful Next.js build can still leave public assets out of the runtime image.
./dc run --rm --no-deps --pull never -T web sh -ec '
  test -s apps/web/public/soundfold-480.webp
  test -s apps/web/public/soundfold-contact-480.webp
'
setup=(./dc run --rm --no-deps --pull never -T setup)
"${setup[@]}" python - <<'PY'
import os
from urllib.parse import urlsplit

import redis

if os.getenv("SUPER_ADMIN_EMAIL") or os.getenv("SUPER_ADMIN_PASSWORD"):
    raise SystemExit("Clear bootstrap credentials first.")
for name in ("DATABASE_URL", "MIGRATION_DATABASE_URL", "WORKER_DATABASE_URL"):
    url = urlsplit(os.environ[name])
    if (url.hostname, url.port, url.path) != ("host.docker.internal", 5432, "/voxteron"):
        raise SystemExit(f"{name} does not match the database being backed up.")
redis.Redis.from_url(os.environ["REDIS_URL"], socket_timeout=5, socket_connect_timeout=5).ping()
PY
"${setup[@]}" python - < BE/deploy/check_host_logins.py
check_master BE "$be"
check_master FE "$fe"
test "$(git -C BE rev-parse HEAD)" = "$be"
test "$(git -C FE rev-parse HEAD)" = "$fe"
touch "$save/build-checked"

progress backup
./dc stop web app admin api worker
sudo -n -u postgres -- /usr/bin/pg_dump -w -p 5432 -Fc -d voxteron > "$save/voxteron.dump"
pg_restore --list "$save/voxteron.dump" > "$save/contents.txt"
grep -qF alembic_version "$save/contents.txt"
touch "$save/dump-checked"

progress migration
"${setup[@]}"
"${setup[@]}" python -m alembic current --check-heads
touch "$save/schema-checked"

progress startup
./dc up -d --no-deps --no-build --pull never --wait --wait-timeout 300 "${services[@]}"
./dc exec -T worker python -m app.worker --check
for endpoint in live ready; do
  curl -fsS --max-time 10 "http://127.0.0.1:8181/health/$endpoint" >/dev/null
done
for path in / /login /contact /soundfold-480.webp /soundfold-contact-480.webp /app /admin; do
  code=$(curl -sS --retry 5 --retry-all-errors --max-time 20 -o /dev/null -w '%{http_code}' \
    -H 'Host: voxteron.stackfolks.com' -H 'X-Forwarded-Proto: https' "http://127.0.0.1:8180$path")
  case "$path:$code" in
    /app:30[2378]|/admin:30[2378]) ;;
    /app:*|/admin:*) exit 1 ;;
    *:200) ;;
    *) echo "$path failed with HTTP $code"; exit 1 ;;
  esac
done
./dc exec -T web node --input-type=module -e '
  for (const name of ["APP_ZONE_URL", "ADMIN_ZONE_URL"]) {
    const response = await fetch(new URL("/api/health", process.env[name]), {signal: AbortSignal.timeout(10000)});
    if (!response.ok || (await response.json()).ok !== true) throw new Error(name + " unavailable");
  }
'
curl -fsS --max-time 15 https://voxteron.stackfolks.com/health/ready >/dev/null
progress "Deployed BE $be FE $fe"
