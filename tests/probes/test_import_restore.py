"""Check what a database import does with real backups and damaged files."""
import json
from pathlib import Path
import subprocess

from ..bench import CheckFailed, check, docker, name, wait
from ..running import database
from ..workloads import healthy

POSTGRES = "postgres:15.15-alpine"
MYSQL = "mysql:8.4.7"
MARIADB = "mariadb:11.4.8"
MONGO = "mongo:7.0.28"
BEFORE = "Original row"
AFTER = "Changed row"
OTHER = "Second database row"
READ = "SELECT marker FROM probe_data"


def _exec(container, *args):
    try:
        return docker("exec", container, *args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The database command failed") from None


def _query(container, engine, sql, target=""):
    if engine == "postgresql":
        script = ('PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -XAtq -v ON_ERROR_STOP=1 '
                  '-U "$POSTGRES_USER" -d "${2:-$POSTGRES_DB}" -c "$1"')
    else:
        prefix, client = ("MYSQL", "mysql") if engine == "mysql" else ("MARIADB", "mariadb")
        script = (f'MYSQL_PWD="${prefix}_ROOT_PASSWORD" {client} -h 127.0.0.1 -u root -NBr '
                  f'"${{2:-${prefix}_DATABASE}}" -e "$1"')
    return _exec(container, "sh", "-ec", script, "query", sql, target)


def _db(bench, engine, image, **fields):
    route, _ = database(bench, engine, image, **fields)
    container = route.split("/")[1]
    bench.step = f"Wait for the running {engine} database"
    healthy(container)
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running database status", 90)
    if engine != "mongodb":
        def answers():
            try:
                return _query(container, engine, "SELECT 1") == "1"
            except CheckFailed:
                return False

        wait(answers, "a SQL reply over TCP", 90)
    return route, container


def _write_row(container, engine, target="", marker=BEFORE):
    _query(container, engine, "CREATE TABLE probe_data (marker VARCHAR(100) NOT NULL)", target)
    _query(container, engine, f"INSERT INTO probe_data VALUES ('{marker}')", target)


def _change_row(container, engine, target=""):
    _query(container, engine, f"UPDATE probe_data SET marker = '{AFTER}'", target)


def _host(*args):
    try:
        result = subprocess.run(["sudo", "-n", *args], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise CheckFailed("The runner could not read or prepare a backup file") from None
    check(result.returncode == 0, "A runner command for the backup file failed")


def _backup(bench, route, **fields):
    """Run one local backup and return the path of its file."""
    bench.step = "Run a local backup"
    data = dict(frequency="0 0 * * *", enabled=False, backup_now=True, save_s3=False) | fields
    schedule = f"{route}/backups/{bench.api('POST', route + '/backups', 201, data)['uuid']}"

    def finished():
        rows = bench.api("GET", schedule + "/executions")
        rows = (rows["executions"] if isinstance(rows, dict) else rows) or []
        check(not any(row["status"] == "failed" for row in rows), "The local backup failed")
        return rows[0] if rows and rows[0]["status"] == "success" else None

    return wait(finished, "a successful local backup", 120)["filename"]


def _file(text):
    path = Path("/tmp") / (name() + ".sql")
    path.write_text(text)
    path.chmod(0o644)
    return str(path)


def _start(bench, route, path, **fields):
    bench.step = "Import the backup file from the server"
    return bench.api("POST", route + "/imports", 202, dict(source="server", path=path) | fields)["id"]


def _end(bench, route, activity):
    bench.step = "Wait for the import to end"

    def ended():
        status = bench.api("GET", f"{route}/imports/{activity}")["status"]
        return None if status in ("queued", "pending", "running", "in_progress") else status

    return wait(ended, "the end of the import", 120)


def _import(bench, route, path, **fields):
    return _end(bench, route, _start(bench, route, path, **fields))


def test_PRIR_01(bench):
    """Restore the own backup of a MySQL database that has a view."""
    route, container = _db(bench, "mysql", MYSQL, mysql_database="shop", mysql_user="shop_user")
    bench.step = "Write a row and create a view"
    _write_row(container, "mysql")
    _query(container, "mysql", "CREATE VIEW probe_view AS SELECT marker FROM probe_data")
    path = _backup(bench, route)
    _change_row(container, "mysql")
    status = _import(bench, route, path, replace_existing=True)
    check(status == "finished", "The import of the own backup of a database with a view failed")
    check(_query(container, "mysql", READ) == BEFORE, "The import did not recover the row")


def test_PRIR_02(bench):
    """Keep the main MariaDB database unchanged when the backup of a second database is restored."""
    route, container = _db(bench, "mariadb", MARIADB, mariadb_database="shop", mariadb_user="shop_user")
    bench.step = "Write different rows to the main and a second database"
    _write_row(container, "mariadb")
    _query(container, "mariadb", "CREATE DATABASE archive")
    _write_row(container, "mariadb", "archive", OTHER)
    path = _backup(bench, route, databases_to_backup="archive")
    _change_row(container, "mariadb")
    _import(bench, route, path, replace_existing=True)
    bench.step = "Read the main database"
    check(_query(container, "mariadb", READ) == AFTER,
          "The backup of the second database was written into the main database")


def test_PRIR_03(bench):
    """Restore a PostgreSQL dump of all databases when one name has an apostrophe."""
    route, container = _db(bench, "postgresql", POSTGRES)
    other = "Team's data"
    bench.step = "Create a second database with an apostrophe in its name"
    _query(container, "postgresql", f'CREATE DATABASE "{other}"')
    _write_row(container, "postgresql", other)
    path = _backup(bench, route, dump_all=True)
    _change_row(container, "postgresql", other)
    status = _import(bench, route, path, dump_all=True)
    check(status == "finished", "The restore of all databases failed")
    check(_query(container, "postgresql", READ, other) == BEFORE, "The second database did not recover its row")


def test_PRIR_04(bench):
    """Keep PostgreSQL data and report a failure for a damaged dump of all databases."""
    route, container = _db(bench, "postgresql", POSTGRES)
    bench.step = "Write a row to a second database"
    _query(container, "postgresql", "CREATE DATABASE archive")
    _write_row(container, "postgresql", "archive")
    path = _file("-- PostgreSQL database cluster dump\nCREATE TABLE broken (\n")
    status = _import(bench, route, path, dump_all=True)
    check(status != "finished", "The import of a damaged dump of all databases reports success")
    bench.step = "Read the second database"
    kept = _query(container, "postgresql", "SELECT count(*) FROM pg_database WHERE datname = 'archive'")
    check(kept == "1", "The failed import deleted a database")


def test_PRIR_05(bench):
    """Keep MariaDB databases when a damaged dump of all databases is imported."""
    route, container = _db(bench, "mariadb", MARIADB)
    bench.step = "Write a row to a second database"
    _query(container, "mariadb", "CREATE DATABASE archive")
    _write_row(container, "mariadb", "archive")
    status = _import(bench, route, _file("this is a damaged file\n"), dump_all=True)
    check(status != "finished", "The import of a damaged file reports success")
    bench.step = "Look for the second database"
    kept = _query(container, "mariadb",
                  "SELECT count(*) FROM information_schema.schemata WHERE schema_name = 'archive'")
    check(kept == "1", "The failed import deleted a database")


def test_PRIR_06(bench):
    """Report success for a MongoDB import only when the backed up document is back."""
    route, container = _db(bench, "mongodb", MONGO, mongo_initdb_root_username="Backup_Owner")

    def mongo(javascript):
        query = f"const probe = db.getSiblingDB('shop'); {javascript}"
        return _exec(container, "sh", "-ec",
                     'mongosh --quiet --host 127.0.0.1 --authenticationDatabase admin '
                     '-u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --eval "$1"',
                     "query", query)

    bench.step = "Write a MongoDB document"
    mongo(f"probe.items.insertOne({{_id: 1, marker: {json.dumps(BEFORE)}}})")
    path = _backup(bench, route, databases_to_backup="shop")
    mongo(f"probe.items.updateOne({{_id: 1}}, {{$set: {{marker: {json.dumps(AFTER)}}}}})")
    status = _import(bench, route, path)
    bench.step = "Compare the import status with the document"
    restored = mongo("print(probe.items.findOne({_id: 1}).marker)") == BEFORE
    check(restored or status != "finished", "The import reports success but the document was not restored")


def test_PRIR_07(bench):
    """Restore a MariaDB dump of all databases from a server file with spaces in its name."""
    route, container = _db(bench, "mariadb", MARIADB, mariadb_database="shop")
    bench.step = "Write rows to two databases"
    _write_row(container, "mariadb")
    _query(container, "mariadb", "CREATE DATABASE archive")
    _write_row(container, "mariadb", "archive", OTHER)
    source = _backup(bench, route, dump_all=True)
    path = f"/tmp/all databases {name()}.sql.gz"
    _host("cp", "--", source, path)
    _change_row(container, "mariadb")
    _change_row(container, "mariadb", "archive")
    status = _import(bench, route, path, dump_all=True)
    check(status == "finished", "The restore of all databases failed")
    check(_query(container, "mariadb", READ) == BEFORE, "The main database did not recover its row")
    check(_query(container, "mariadb", READ, "archive") == OTHER, "The second database did not recover its row")


def test_PRIR_08(bench):
    """Leave no import files on the server or in the container after a failed import."""
    route, container = _db(bench, "postgresql", POSTGRES)
    _write_row(container, "postgresql")
    before = set(Path("/tmp").glob("restore_*"))
    status = _import(bench, route, _file("CREATE TABLE broken (\n"), replace_existing=True)
    check(status == "error", "The import of a damaged file did not end with an error")
    check(_query(container, "postgresql", READ) == BEFORE, "The failed import changed the database")
    bench.step = "Wait for the cleanup of the import files"
    wait(lambda: not set(Path("/tmp").glob("restore_*")) - before, "no import files on the server", 45)
    wait(lambda: _exec(container, "find", "/tmp", "-name", "restore_*") == "",
         "no import files in the container", 45)


def test_PRIR_09(bench):
    """Refuse a second import and end the first one with a failure when the database stops."""
    route, _ = _db(bench, "postgresql", POSTGRES)
    path = _file("SELECT pg_sleep(100);\n")
    activity = _start(bench, route, path)
    bench.step = "Request a second import while the first one runs"
    bench.api("POST", route + "/imports", 409, {"source": "server", "path": path})
    bench.step = "Stop the database during the import"
    bench.api("POST", route + "/stop", 200, {})
    status = _end(bench, route, activity)
    check(status != "finished", "The interrupted import reports success")
