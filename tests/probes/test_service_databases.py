"""Check databases that are part of a Compose service: detection, public port, backup and import."""
import json
import os
from pathlib import Path
import subprocess

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded
from ..running import database, host, inspect, service

POSTGRES = "postgres:15.15-alpine"
MYSQL = "mysql:8.4.7"
MARIADB = "mariadb:11.4.8"
PASSWORD = "Bench_pass_1"


def _exec(container, *args):
    try:
        return docker("exec", container, *args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The database command failed") from None


def _answers(container, script, what):
    def ready():
        try:
            _exec(container, "sh", "-ec", script)
        except CheckFailed:
            return False
        return True

    wait(ready, what, 120)


def _host(*args):
    try:
        result = subprocess.run(["sudo", "-n", *args], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise CheckFailed("The runner command did not run") from None
    check(result.returncode in (0, 1), "The runner command failed")
    return result


def _created(bench, compose):
    """Create a Compose service without a start. Return the names of its detected databases."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create the service"
    uuid = bench.api("POST", "services", 201, {"project_uuid": project, "environment_name": "production",
                                              "server_uuid": server, "name": name(),
                                              "docker_compose_raw": encoded(compose)})["uuid"]
    bench.step = "List the databases of the service"
    return [row["name"] for row in bench.api("GET", f"services/{uuid}/databases")]


def _started(bench, image, environment, secret=""):
    """Start a service with one database named db. Return the database route and container."""
    compose = f"services:\n  db:\n    image: '{image}'\n    environment:\n"
    compose += "".join(f"      - {line}\n" for line in environment)
    if secret:
        compose += ("    volumes:\n      - type: bind\n        source: ./secret.txt\n"
                    f"        target: /run/secrets/bench\n        content: '{secret}'\n")
    route, [container] = service(bench, compose, "db")
    bench.step = "Find the database of the service"
    [row] = bench.api("GET", route + "/databases")
    return f"{route}/databases/{row['uuid']}", row["uuid"], container["Name"].lstrip("/")


def _running(bench, route):
    bench.step = "Wait for the running status of the database"
    wait(lambda: str(bench.api("GET", route)["status"]).startswith("running"), "the running database status", 150)


def _sql(statement):
    """Run a statement in the database of the test instance and return the first output line."""
    if os.environ["DATABASE"] == "sqlite":
        script = ("import sqlite3,sys\n"
                  "with sqlite3.connect(sys.argv[1], timeout=10) as db:\n"
                  "    row = db.execute(sys.argv[2]).fetchone()\n"
                  "print('|'.join(str(value) for value in row) if row else '')\n")
        result = _host("python3", "-c", script, "/data/coolify/sqlite/coolify.sqlite", statement)
        check(result.returncode == 0, "The statement on the instance database failed")
        return result.stdout.decode().strip()
    return _exec("coolify-db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "coolify", "-d", "coolify",
                 "-c", statement).split("\n")[0]


def _scheduled(bench, database_uuid, selected=None):
    """Run one backup of a service database. Return its status, database name and file.

    The API has no route for these schedules, so the row goes into the instance database, as the page does it.
    """
    bench.step = "Add a backup schedule that runs every minute"
    schedule = name()
    value = f"'{selected}'" if selected else "NULL"
    created = _sql(
        "INSERT INTO scheduled_database_backups (uuid, enabled, frequency, database_type, database_id, team_id, "
        "save_s3, dump_all, databases_to_backup, created_at, updated_at) "
        f"SELECT '{schedule}', TRUE, '* * * * *', 'App\\Models\\ServiceDatabase', d.id, p.team_id, FALSE, FALSE, "
        f"{value}, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM service_databases d "
        "JOIN services s ON s.id = d.service_id JOIN environments e ON e.id = s.environment_id "
        f"JOIN projects p ON p.id = e.project_id WHERE d.uuid = '{database_uuid}' RETURNING uuid")
    check(created == schedule, "The backup schedule was not added")
    bench.step = "Wait for the scheduled backup"
    read = ("SELECT x.status, x.database_name, x.filename FROM scheduled_database_backup_executions x "
            "JOIN scheduled_database_backups b ON b.id = x.scheduled_database_backup_id "
            f"WHERE b.uuid = '{schedule}' AND x.status <> 'running' ORDER BY x.id LIMIT 1")
    try:
        return wait(lambda: _sql(read) or None, "a finished scheduled backup", 180).split("|")
    finally:
        _sql(f"UPDATE scheduled_database_backups SET enabled = FALSE WHERE uuid = '{schedule}' RETURNING uuid")


def _file(text):
    path = Path("/tmp") / (name() + ".sql")
    path.write_text(text)
    path.chmod(0o644)
    return str(path)


def _import(bench, route, path, **fields):
    bench.step = "Import the backup file from the server"
    activity = bench.api("POST", route + "/imports", 202, dict(source="server", path=path) | fields)["id"]
    bench.step = "Wait for the import to end"

    def ended():
        status = bench.api("GET", f"{route}/imports/{activity}")["status"]
        return None if status in ("queued", "pending", "running", "in_progress") else status

    return wait(ended, "the end of the import", 120)


def _proxied(bench, route, uuid, port):
    bench.step = "Make the database public"
    bench.api("PATCH", route, 200, {"is_public": True, "public_port": port})
    bench.step = "Wait for the proxy container"
    wait(lambda: (inspect(uuid + "-proxy") or {}).get("State", {}).get("Running"), "the database proxy", 90)


def test_PRSB_01(bench):
    """Detect a PostgreSQL database whose image comes from a registry with a port."""
    found = _created(bench, "services:\n  db:\n    image: 'localhost:5000/library/postgres:15.15-alpine'\n"
                            "    environment:\n      - POSTGRES_PASSWORD=value\n")
    check(found == ["db"], "The service does not list its database")


def test_PRSB_02(bench):
    """Detect a PostgreSQL database whose image is pinned by digest without a tag."""
    found = _created(bench, f"services:\n  db:\n    image: 'postgres@sha256:{'a' * 64}'\n"
                            "    environment:\n      - POSTGRES_PASSWORD=value\n")
    check(found == ["db"], "The service does not list its database")


def test_PRSB_03(bench):
    """Publish a public port for a MongoDB database of a service."""
    route, uuid, _ = _started(bench, "mongo:7.0.28", ["MONGO_INITDB_ROOT_USERNAME=owner",
                                                      f"MONGO_INITDB_ROOT_PASSWORD={PASSWORD}"])
    _running(bench, route)
    _proxied(bench, route, uuid, 18401)


def test_PRSB_04(bench):
    """Publish a public port for a MariaDB database whose image name has the registry docker.io."""
    route, uuid, _ = _started(bench, "docker.io/library/" + MARIADB, [f"MARIADB_ROOT_PASSWORD={PASSWORD}"])
    _running(bench, route)
    _proxied(bench, route, uuid, 18402)


def test_PRSB_05(bench):
    """Back up the configured PostgreSQL database of a service when its name comes from a file."""
    route, uuid, container = _started(bench, POSTGRES, [f"POSTGRES_PASSWORD={PASSWORD}",
                                                        "POSTGRES_DB_FILE=/run/secrets/bench"], secret="shop")
    _answers(container, 'psql -h 127.0.0.1 -U postgres -d shop -c "SELECT 1"', "the database of the file")
    _running(bench, route)
    status, chosen, _ = _scheduled(bench, uuid)
    check(status == "success", "The backup did not succeed")
    check(chosen == "shop", "The backup holds another database than the configured one")


def test_PRSB_06(bench):
    """Back up a MySQL database of a service when the root password comes from a file."""
    route, uuid, container = _started(bench, MYSQL, ["MYSQL_ROOT_PASSWORD_FILE=/run/secrets/bench",
                                                     "MYSQL_DATABASE=shop"], secret=PASSWORD)
    _answers(container, 'MYSQL_PWD="$(cat /run/secrets/bench)" mysql -h 127.0.0.1 -u root shop -e "SELECT 1"',
             "a SQL reply")
    _running(bench, route)
    status, _, _ = _scheduled(bench, uuid)
    check(status == "success", "The backup did not succeed with the password from a file")


def test_PRSB_07(bench):
    """Back up a MongoDB database of a service when the root password comes from a file."""
    route, uuid, container = _started(bench, "mongo:7.0.28", [
        "MONGO_INITDB_ROOT_USERNAME=owner", "MONGO_INITDB_ROOT_PASSWORD_FILE=/run/secrets/bench"], secret=PASSWORD)
    _answers(container, 'mongosh --quiet --host 127.0.0.1 --authenticationDatabase admin -u owner '
                        '-p "$(cat /run/secrets/bench)" --eval "db.getSiblingDB(\'shop\').items.insertOne({a: 1})"',
             "a MongoDB reply")
    _running(bench, route)
    status, _, _ = _scheduled(bench, uuid, "shop")
    check(status == "success", "The backup did not succeed with the password from a file")


def test_PRSB_08(bench):
    """Keep other databases out of a MongoDB 4 backup of one selected database."""
    route, uuid, container = _started(bench, "mongo:4.4.29", ["MONGO_INITDB_ROOT_USERNAME=owner",
                                                             f"MONGO_INITDB_ROOT_PASSWORD={PASSWORD}"])
    login = f"mongo --quiet --host 127.0.0.1 --authenticationDatabase admin -u owner -p {PASSWORD} --eval "
    write = "; ".join(f"db.getSiblingDB({json.dumps(target)}).items.insertOne({{v: {json.dumps(marker)}}})"
                      for target, marker in (("shop", "selected_marker"), ("payroll", "unselected_marker")))
    _answers(container, f"{login}'{write}'", "a MongoDB reply")
    _running(bench, route)
    status, _, path = _scheduled(bench, uuid, "shop")
    check(status == "success", "The backup did not succeed")

    def holds(marker):
        script = 'gunzip -c "$1" | grep -a -q -- "$2"'
        return _host("sh", "-c", script, "find", path, marker).returncode == 0

    bench.step = "Read the backup file"
    check(holds("selected_marker"), "The backup lacks the selected database")
    check(not holds("unselected_marker"), "The backup holds a database that was not selected")


def test_PRSB_09(bench):
    """Restore a dropped MariaDB user from a dump of all databases with users turned on."""
    route, _ = database(bench, "mariadb", MARIADB)
    container = route.split("/")[1]
    root = 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb -h 127.0.0.1 -u root -e '
    login = f'MYSQL_PWD={PASSWORD} mariadb -h "$(hostname -i | cut -d" " -f1)" -u bench_user -e "SELECT 1"'
    _answers(container, root + '"SELECT 1"', "a SQL reply")
    _running(bench, route)
    bench.step = "Create a database user"
    _exec(container, "sh", "-ec", root + f"\"CREATE USER bench_user@'%' IDENTIFIED BY '{PASSWORD}'\"")
    _answers(container, login, "the login of the new user")
    bench.step = "Back up all databases"
    schedule = bench.api("POST", route + "/backups", 201, {"frequency": "0 0 * * *", "enabled": False,
                                                           "backup_now": True, "save_s3": False,
                                                           "dump_all": True})["uuid"]

    def finished():
        rows = bench.api("GET", f"{route}/backups/{schedule}/executions")
        rows = (rows["executions"] if isinstance(rows, dict) else rows) or []
        check(not any(row["status"] == "failed" for row in rows), "The local backup failed")
        return rows[0] if rows and rows[0]["status"] == "success" else None

    path = wait(finished, "a successful local backup", 120)["filename"]
    bench.step = "Drop the user"
    _exec(container, "sh", "-ec", root + "\"DROP USER bench_user@'%'\"")
    status = _import(bench, route, path, dump_all=True, restore_mysql_users=True)
    check(status == "finished", "The restore of all databases with users failed")
    bench.step = "Log in as the restored user"
    try:
        _exec(container, "sh", "-ec", login)
    except CheckFailed:
        raise CheckFailed("The restored user cannot log in") from None


def test_PRSB_10(bench):
    """Import an SQL file into a MySQL database of a service whose root password comes from a file."""
    route, _, container = _started(bench, MYSQL, ["MYSQL_ROOT_PASSWORD_FILE=/run/secrets/bench",
                                                  "MYSQL_DATABASE=shop"], secret=PASSWORD)
    client = 'MYSQL_PWD="$(cat /run/secrets/bench)" mysql -h 127.0.0.1 -u root -NB shop -e '
    _answers(container, client + '"SELECT 1"', "a SQL reply")
    _running(bench, route)
    status = _import(bench, route, _file("CREATE TABLE imported (a INT);\n"))
    check(status == "finished", "The import into the service database failed")
    bench.step = "Look for the imported table"
    check(_exec(container, "sh", "-ec", client + '"SHOW TABLES"') == "imported", "The imported table is missing")
