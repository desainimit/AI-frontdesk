"""Generate private environment files for a fresh sibling BE/FE installation."""

import base64
import os
import secrets
from pathlib import Path


def init_env(backend: Path, frontend: Path) -> None:
    if any(p.exists() for p in (backend, frontend)):
        raise SystemExit(
            "An environment file already exists. Keep it and configure the existing installation."
        )
    if not frontend.parent.is_dir():
        raise SystemExit("Run from the BE repository with FE checked out beside it.")
    key = base64.b64encode(secrets.token_bytes(32)).decode()
    session = base64.b64encode(secrets.token_bytes(32)).decode()
    address = "host.docker.internal:5433/receptra-db"
    values = {
        backend: f"""ENVIRONMENT=production
LOG_LEVEL=INFO

DATABASE_URL=postgresql+asyncpg://receptra_app:{secrets.token_hex(32)}@{address}
# Fill in the URL-encoded password of the existing database owner.
MIGRATION_DATABASE_URL=postgresql+asyncpg://receptra:CHANGE_ME@{address}
WORKER_DATABASE_URL=postgresql+asyncpg://receptra_worker:{secrets.token_hex(32)}@{address}
COMPOSE_PROFILES=
POSTGRES_PASSWORD=
POSTGRES_APP_PASSWORD=
POSTGRES_WORKER_PASSWORD=
# Supply the reachable Redis URL, or set COMPOSE_PROFILES=redis for bundled Redis.
REDIS_URL=
DB_POOL_SIZE=5
DB_MAX_OVERFLOW=5
DEPENDENCY_TIMEOUT_SECONDS=2

SUPER_ADMIN_EMAIL=
SUPER_ADMIN_PASSWORD=
SUPER_ADMIN_NAME="Super Admin"

SECRET_ENCRYPTION_KEYS='{{"k1":"{key}"}}'
SECRET_ENCRYPTION_ACTIVE_KEY=k1
STREAM_TOKEN_KEY={secrets.token_urlsafe(48)}
TENANT_AUTH_PUBLIC_ORIGIN=https://receptra.veltronyx.com
TELEPHONY_PUBLIC_BASE_URL=https://receptra.veltronyx.com
SAFETY_SEMANTIC_ENABLED=true
CALLER_MOOD_ENABLED=true

KNOWLEDGE_STORAGE_BACKEND=s3
KNOWLEDGE_LOCAL_PATH=/srv/app/data/knowledge
KNOWLEDGE_S3_BUCKET=
KNOWLEDGE_S3_REGION=
KNOWLEDGE_S3_ENDPOINT=
AWS_ACCESS_KEY_ID=
AWS_SECRET_ACCESS_KEY=
AWS_SESSION_TOKEN=
OTEL_EXPORTER_OTLP_ENDPOINT=
OTEL_EXPORTER_OTLP_HEADERS=

APP_DOMAIN=receptra.veltronyx.com
API_DOMAIN=receptra.veltronyx.com
BACKEND_IMAGE=frontdesk-api:1.0.0
WORKER_IMAGE=frontdesk-worker:1.0.0
WEB_IMAGE=frontdesk-web:1.0.0
""",
        frontend: f"""APP_ORIGIN=https://receptra.veltronyx.com
BACKEND_API_URL=http://api:8181
APP_ZONE_URL=http://app:8180
ADMIN_ZONE_URL=http://admin:8180
SESSION_ENCRYPTION_KEY={session}
""",
    }
    created: list[Path] = []
    try:
        for path, content in values.items():
            with os.fdopen(
                os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                "w",
                encoding="utf-8",
                newline="\n",
            ) as f:
                created.append(path)
                f.write(content)
    except OSError:
        for path in created:
            path.unlink()
        raise


if __name__ == "__main__":
    init_env(Path(".env"), Path("../FE/.env"))
    print(
        "Created BE/.env and FE/.env. Set the owner password, Redis, S3 and first admin in BE/.env."
    )
