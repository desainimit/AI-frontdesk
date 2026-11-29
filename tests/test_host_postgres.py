import pytest

from deploy.host_postgres import validate_names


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
