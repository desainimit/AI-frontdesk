"""Allow this Compose deployment to reach an Ubuntu host PostgreSQL cluster."""

import argparse
import ipaddress
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote, urlsplit


def output(*args: str) -> str:
    return subprocess.check_output(args, text=True).strip()


def validate_names(database: str, roles: list[str]) -> None:
    for label, name in (("database name", database), ("MIGRATION_DATABASE_URL username", roles[0])):
        if (
            not name
            or len(name.encode()) > 63
            or not name.isprintable()
            or any(c in name for c in ('"', "\\"))
        ):
            raise SystemExit(
                f"Check the {label}: the helper requires 1-63 bytes of printable text "
                "without double quotes or backslashes."
            )
    for label, role in zip(("DATABASE_URL", "WORKER_DATABASE_URL"), roles[1:], strict=True):
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", role):
            raise SystemExit(
                f"Check the username in {label}. Backend setup requires a lowercase role "
                "starting with a letter or underscore, using only a-z, 0-9 and underscores "
                "(up to 63 characters)."
            )
    if len(set(roles)) != 3:
        raise SystemExit("Use distinct PostgreSQL usernames for migration, API and worker URLs.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="apply the displayed plan")
    args = parser.parse_args()
    compose = (
        "docker",
        "compose",
        "--env-file",
        ".env",
        "--env-file",
        "../FE/.env",
        "-f",
        "deploy/docker-compose.yml",
        "-f",
        "deploy/compose.host-caddy.yml",
    )
    config = json.loads(output(*compose, "config", "--format", "json"))
    env: dict[str, str] = config["services"]["setup"]["environment"]
    urls = [
        urlsplit(env[k]) for k in ("MIGRATION_DATABASE_URL", "DATABASE_URL", "WORKER_DATABASE_URL")
    ]
    owner = urls[0]
    port = str(owner.port or 5432)
    database = unquote(owner.path.removeprefix("/"))
    roles = [unquote(u.username or "") for u in urls]
    for u in urls:
        if (
            u.hostname not in {"localhost", "127.0.0.1", "host.docker.internal"}
            or (u.port or 5432) != int(port)
            or u.path != owner.path
        ):
            raise SystemExit("All three URLs must target one database on this Ubuntu host.")
    validate_names(database, roles)

    network = config["networks"]["default"]["name"]
    pools = json.loads(output("docker", "network", "inspect", network))[0]["IPAM"]["Config"]
    subnets = [ipaddress.ip_network(p["Subnet"]) for p in pools if "Subnet" in p]
    (subnet,) = [s for s in subnets if s.version == 4]
    gateway = str(
        ipaddress.IPv4Address(
            output(
                *compose,
                "run",
                "--rm",
                "--no-deps",
                "-T",
                "setup",
                "python",
                "-c",
                "import socket; print(socket.gethostbyname('host.docker.internal'))",
            )
        )
    )
    clusters = [
        line.split()[:2]
        for line in output("pg_lsclusters", "-h").splitlines()
        if line.split()[2:4] == [port, "online"]
    ]
    if len(clusters) != 1:
        raise SystemExit(f"Expected one online Ubuntu PostgreSQL cluster on port {port}.")
    version, cluster = clusters[0]
    psql = (
        "sudo",
        "-u",
        "postgres",
        "psql",
        "-XAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-h",
        "/var/run/postgresql",
        "-p",
        port,
        "-d",
        "dbname='" + database.replace("'", "\\'") + "'",
        "-c",
    )
    listeners = output(*psql, "SHOW listen_addresses")
    addresses = [item.strip() for item in listeners.split(",") if item.strip()]
    if set(addresses) - {"localhost", "127.0.0.1", "::1", gateway}:
        raise SystemExit("Cluster already has other listeners. Review its configuration manually.")
    restart = gateway not in addresses
    hba = Path(output(*psql, "SHOW hba_file"))
    rule = f'host "{database}" ' + ",".join(f'"{r}"' for r in roles) + f" {subnet} scram-sha-256"
    add_rule = rule not in output("sudo", "cat", str(hba)).splitlines()
    print(f"Cluster {version}/{cluster}, port {port}, database {database}")
    print(f"Listener: {gateway}. Restart needed: {restart}.")
    print(f"HBA rule in {hba} (append needed: {add_rule}):\n{rule}")
    if not args.apply:
        return
    if add_rule:
        subprocess.run(
            ["sudo", "tee", "-a", str(hba)],
            input=f"\n{rule}\n",
            text=True,
            stdout=subprocess.DEVNULL,
            check=True,
        )
    if restart:
        target = ",".join([*addresses, gateway])
        output(*psql, f"ALTER SYSTEM SET listen_addresses = '{target}'")
        subprocess.run(["sudo", "pg_ctlcluster", version, cluster, "restart"], check=True)
    elif add_rule:
        output(*psql, "SELECT pg_reload_conf()")


if __name__ == "__main__":
    main()
