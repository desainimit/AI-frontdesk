"""Run through stdin inside the setup image before applying migrations."""

import asyncio
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


async def check() -> None:
    for setting in ("MIGRATION_DATABASE_URL", "DATABASE_URL", "WORKER_DATABASE_URL"):
        engine = create_async_engine(os.environ[setting], connect_args={"timeout": 8})
        try:
            async with engine.connect() as connection:
                can_create = await connection.scalar(
                    text("SELECT has_schema_privilege(current_user, 'public', 'CREATE')")
                )
                if setting == "MIGRATION_DATABASE_URL" and not can_create:
                    raise SystemExit("Migration login lacks CREATE on schema public.")
        except Exception:
            raise SystemExit(
                f"Connection failed using {setting}. Check its host, port, username "
                "and URL-encoded password, and the PostgreSQL authentication rules."
            ) from None
        finally:
            await engine.dispose()


if __name__ == "__main__":
    asyncio.run(check())
