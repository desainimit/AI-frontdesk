import base64
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from deploy.host_postgres import check_owner, prepare_database, validate_names
from deploy.init_host_env import init_env


def test_database_and_owner_can_use_mixed_case_and_punctuation() -> None:
    validate_names("Receptra-Production", ["Receptra Owner", "receptra_api", "receptra_worker"])


@pytest.mark.parametrize(
    ("database", "roles", "field"),
    [
        ("", ["owner", "api", "worker"], "database name"),
        ("db", ['bad"owner', "api", "worker"], "MIGRATION_DATABASE_URL"),
        ("db", ["owner", "API-user", "worker"], "username in DATABASE_URL"),
        ("db", ["owner", "api", "Worker"], "username in WORKER_DATABASE_URL"),
        ("db", ["owner", "api", "api"], "distinct"),
    ],
)
def test_invalid_settings_identify_the_field(database: str, roles: list[str], field: str) -> None:
    with pytest.raises(SystemExit, match=field):
        validate_names(database, roles)


def test_swapped_owner_reports_the_setting_before_changes() -> None:
    with (
        patch("deploy.host_postgres.output", return_value="receptra"),
        pytest.raises(SystemExit, match=r"MIGRATION_DATABASE_URL.*receptra_app.*receptra"),
    ):
        check_owner(("psql",), "receptra_app")


def test_prepare_shared_cluster_creates_only_missing_login() -> None:
    with (
        patch("deploy.host_postgres.output", side_effect=["", "", "", "", "1", ""]) as sql,
        patch("deploy.host_postgres.subprocess.run") as run,
    ):
        prepare_database(
            ("psql",),
            "16",
            "5433",
            ["receptra", "app", "worker"],
            ["existing-owner", "existing-app", "worker-password"],
        )
    assert run.call_count == 2
    assert run.call_args_list[0].args[0][-1] == "postgresql-16-pgvector"
    create = run.call_args_list[1]
    assert create.args[0][-1] == "worker"
    assert create.kwargs["input"] == "worker-password\nworker-password\n"
    assert "worker-password" not in create.args[0]
    assert any(
        c.args[-1] == 'GRANT USAGE, CREATE ON SCHEMA public TO "receptra"'
        for c in sql.call_args_list
    )


def test_generated_envs_use_production_names_and_preserve_existing_keys(tmp_path: Path) -> None:
    be, fe = tmp_path / "BE" / ".env", tmp_path / "FE" / ".env"
    be.parent.mkdir()
    fe.parent.mkdir()
    init_env(be, fe)
    settings = dict(
        line.split("=", 1)
        for line in be.read_text().splitlines()
        if line and not line.startswith("#")
    )
    keyring = json.loads(settings["SECRET_ENCRYPTION_KEYS"].strip("'"))
    assert (
        len(base64.b64decode(keyring[settings["SECRET_ENCRYPTION_ACTIVE_KEY"]], validate=True))
        == 32
    )
    for key, role in (
        ("DATABASE_URL", "receptra_app"),
        ("MIGRATION_DATABASE_URL", "receptra"),
        ("WORKER_DATABASE_URL", "receptra_worker"),
    ):
        assert settings[key].startswith(f"postgresql+asyncpg://{role}:")
        assert settings[key].endswith("@host.docker.internal:5433/receptra-db")
    assert "BACKEND_API_URL=http://api:8181" in fe.read_text()
    before = be.read_bytes(), fe.read_bytes()
    with pytest.raises(SystemExit, match="already exists"):
        init_env(be, fe)
    assert (be.read_bytes(), fe.read_bytes()) == before
