#!/bin/bash
# Test the installed command in a private fixture. No Docker, network or database access.
set -euo pipefail
root=$(mktemp -d)
trap 'rm -rf -- "$root"' EXIT
cp "$(dirname "$0")/release.sh" "$root/"
cd "$root"
export HOME="$root" PATH="$root:$PATH"
mkdir -p BE/deploy FE
printf 'BACKEND_IMAGE=old-api\nWORKER_IMAGE=old-worker\nWEB_IMAGE=old-web\n' > BE/.env
touch FE/.env production.yml BE/deploy/check_host_logins.py
cp BE/.env original
export BE_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
export FE_SHA=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
export SSH_ORIGINAL_COMMAND="release $BE_SHA $FE_SHA"
cat > stub <<'SH'
#!/bin/bash
set -eu
tool=$(basename "$0")
echo "$tool $*" >> "$HOME/events"
case $tool in
  git)
    case $3 in
      branch) echo master ;;
      show) if [[ $FAIL != outdated ]]; then cat release.sh; fi ;;
      status) if [[ $FAIL == dirty ]]; then echo " M changed"; fi ;;
      rev-parse)
        if [[ $FAIL == stale && $4 == FETCH_HEAD ]]; then echo stale
        elif [[ $FAIL == advanced && $4 == FETCH_HEAD ]] && grep -q '^dc build admin' "$HOME/events"; then echo newer
        elif [[ $2 == BE ]]; then echo "$BE_SHA"
        else echo "$FE_SHA"; fi ;;
    esac ;;
  dc)
    case "$*" in
      'config --services') printf '%s\n' admin api app setup web worker ;;
      'ps -q '*) echo "$3" ;;
      'build worker') if [[ $FAIL == build ]]; then exit 1; fi ;;
      'run --rm --no-deps --pull never -T web '*) if [[ $FAIL == assets ]]; then exit 1; fi ;;
      'run --rm --no-deps --pull never -T setup') if [[ $FAIL == migration ]]; then exit 1; fi ;;
    esac ;;
  docker)
    if [[ $* == *Config.Image* ]]; then echo "voxteron-$5:previous"
    elif [[ $2 == inspect ]]; then
      if [[ $FAIL == mismatch && $1 == image ]]; then echo wrong
      else printf 'sha256:%064d\n' 0; fi
    fi ;;
  sudo)
    if [[ $* == *schema-only* ]]; then exit 0; fi
    if [[ $FAIL == backup ]]; then exit 1; fi
    echo dump ;;
  pg_restore) echo alembic_version ;;
  curl)
    case $* in
      */app|*/admin) echo 307 ;;
      */login) if [[ $FAIL == health ]]; then echo 503; else echo 200; fi ;;
      *) echo 200 ;;
    esac ;;
  flock) if [[ $FAIL == busy ]]; then exit 1; fi ;;
esac
SH
for command in git dc docker sudo pg_restore curl flock; do
  cp stub "$command"
  chmod +x "$command"
done

if SSH_ORIGINAL_COMMAND="release $BE_SHA $FE_SHA extra" bash release.sh; then exit 1; fi
test ! -e events
for failure in busy dirty stale outdated mismatch build assets advanced backup migration health; do
  : > events
  cp original BE/.env
  if FAIL=$failure bash release.sh; then echo "Unexpected success for $failure"; exit 1; fi
  case $failure in
    busy|dirty|stale|outdated|mismatch|build|assets|advanced)
      if grep -q '^dc stop' events; then exit 1; fi
      cmp original BE/.env ;;
    backup)
      grep -q '^docker container start api worker web app admin$' events
      cmp original BE/.env ;;
    migration|health)
      if grep -q '^docker container start ' events; then exit 1; fi
      if [[ $failure == migration ]] && grep -q '^dc up ' events; then exit 1; fi ;;
  esac
done
: > events
FAIL=none bash release.sh
grep -q '^dc up .*--no-build --pull never' events
grep -q '^dc exec -T worker python -m app.worker --check' events
grep -q '^dc exec -T web node --input-type=module' events
grep -q '^WEB_IMAGE=voxteron-web:bbbbbbbbbbbb$' BE/.env
test "$(grep -c '^docker image tag ' events)" = 5
echo 'Release checks passed'
