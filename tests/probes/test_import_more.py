"""Check that backups are complete and that imports keep a database usable."""
from pathlib import Path
import subprocess
import uuid

from ..bench import CheckFailed, check, docker, name, wait
from ..running import database
from ..workloads import healthy

POSTGRES = "postgres:15.15-alpine"
MYSQL = "mysql:8.4.7"
MARIADB = "mariadb:11.4.8"
BEFORE = "Original row"
AFTER = "Changed row"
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


def _plain_backup_holds(path, word):
    """Look for a word in a plain SQL backup file of the server."""
    try:
        result = subprocess.run(["sudo", "-n", "grep", "-q", "--", word, path], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise CheckFailed("The runner could not read the backup file") from None
    check(result.returncode in (0, 1), "The runner could not read the backup file")
    return result.returncode == 0


def _password_login(container):
    """Log in over the container network, where PostgreSQL checks the password."""
    script = ('PGPASSWORD="$POSTGRES_PASSWORD" psql -h "$(hostname -i | cut -d" " -f1)" -XAtq '
              '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT 1"')
    try:
        return _exec(container, "sh", "-ec", script) == "1"
    except CheckFailed:
        return False


def _restore_own_backup(bench, route, container):
    path = _backup(bench, route)
    _query(container, "postgresql", "DELETE FROM probe_data")
    status = _import(bench, route, path, replace_existing=True)
    check(status == "finished", "Coolify refused or failed to restore its own backup")
    check(_query(container, "postgresql", READ) != "", "The restore did not bring the row back")


def test_PRIX_01(bench):
    """Include stored procedures in the backup of a MySQL database."""
    route, container = _db(bench, "mysql", MYSQL, mysql_database="shop")
    bench.step = "Create a table and a stored procedure"
    _write_row(container, "mysql")
    _query(container, "mysql", "CREATE PROCEDURE bench_procedure() SELECT marker FROM probe_data")
    path = _backup(bench, route)
    bench.step = "Read the backup file"
    check(_plain_backup_holds(path, "probe_data"), "The backup does not hold the table")
    check(_plain_backup_holds(path, "bench_procedure"), "The backup does not hold the stored procedure")


def test_PRIX_02(bench):
    """Include scheduled events in the backup of a MariaDB database."""
    route, container = _db(bench, "mariadb", MARIADB, mariadb_database="shop")
    bench.step = "Create a table and an event"
    _write_row(container, "mariadb")
    _query(container, "mariadb", "CREATE EVENT bench_event ON SCHEDULE EVERY 1 DAY DO DELETE FROM probe_data")
    path = _backup(bench, route)
    bench.step = "Read the backup file"
    check(_plain_backup_holds(path, "probe_data"), "The backup does not hold the table")
    check(_plain_backup_holds(path, "bench_event"), "The backup does not hold the event")


def test_PRIX_03(bench):
    """Restore an own PostgreSQL backup whose table comment contains the words to program."""
    route, container = _db(bench, "postgresql", POSTGRES)
    bench.step = "Write a table with a comment"
    _write_row(container, "postgresql")
    _query(container, "postgresql", "COMMENT ON TABLE probe_data IS 'Reports sent to program managers'")
    _restore_own_backup(bench, route, container)


def test_PRIX_04(bench):
    """Restore an own PostgreSQL backup with accented text and a row that contains the words to program."""
    route, container = _db(bench, "postgresql", POSTGRES)
    bench.step = "Write accented text and a row"
    _query(container, "postgresql", "CREATE TABLE menu (place VARCHAR(100) DEFAULT 'Menu du caf\u00e9')")
    _write_row(container, "postgresql", marker="Invitation to program managers")
    _restore_own_backup(bench, route, container)


def test_PRIX_05(bench):
    """Keep the password of a new PostgreSQL server after a dump of all databases is restored into it."""
    source, first = _db(bench, "postgresql", POSTGRES)
    target, second = _db(bench, "postgresql", POSTGRES)
    bench.step = "Write a row on the first server"
    _write_row(first, "postgresql")
    check(_password_login(second), "The new server does not accept its password before the restore")
    path = _backup(bench, source, dump_all=True)
    status = _import(bench, target, path, dump_all=True)
    check(status == "finished", "The restore into the new server failed")
    check(_query(second, "postgresql", READ) == BEFORE, "The new server did not receive the row")
    bench.step = "Log in to the new server with its own password"
    check(_password_login(second), "The restore replaced the password that Coolify shows for the new server")


def test_PRIX_06(bench):
    """Keep the database owner when an SQL file replaces a PostgreSQL database."""
    route, container = _db(bench, "postgresql", POSTGRES, postgres_db="shop")
    owner = "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = 'shop'"
    bench.step = "Give the database to an application role"
    _write_row(container, "postgresql")
    _query(container, "postgresql", "CREATE ROLE application LOGIN")
    _query(container, "postgresql", "ALTER DATABASE shop OWNER TO application")
    dump = _exec(container, "sh", "-ec", 'pg_dump -U "$POSTGRES_USER" -d shop')
    status = _import(bench, route, _file(dump + "\n"), replace_existing=True)
    check(status == "finished", "The import of the SQL file failed")
    bench.step = "Read the database owner"
    check(_query(container, "postgresql", owner) == "application", "The database lost its owner")


def test_PRIX_07(bench):
    """Keep the old rows when a MariaDB import stops at a cut off SQL file."""
    route, container = _db(bench, "mariadb", MARIADB, mariadb_database="shop")
    bench.step = "Write the current row"
    _write_row(container, "mariadb")
    cut = ("DROP TABLE IF EXISTS probe_data;\nCREATE TABLE probe_data (marker VARCHAR(100));\n"
           "INSERT INTO probe_data VALUES ('half'),(\n")
    status = _import(bench, route, _file(cut))
    check(status == "error", "The import of a cut off file did not end with an error")
    bench.step = "Read the current row"
    check(_query(container, "mariadb", READ) == BEFORE, "The failed import removed the old row")


def test_PRIX_08(bench):
    """Accept an upload in two parts when the first part is sent a second time."""
    route, _ = _db(bench, "postgresql", POSTGRES)
    parts = [b"-- first part\n".ljust(1023, b"a") + b"\n", b"-- second part\n".ljust(1023, b"b") + b"\n"]
    upload = str(uuid.uuid4())

    def send(index):
        data = {"upload_id": upload, "dzchunkindex": str(index), "dztotalchunkcount": "2",
                "dzchunksize": "1024", "dzchunkbyteoffset": str(index * 1024), "dztotalfilesize": "2048"}
        return bench.http.post(route + "/imports/uploads", data=data, files={"file": ("backup.sql", parts[index])})

    bench.step = "Send the first part two times"
    for _ in range(2):
        response = send(0)
        check(response.status_code == 200, f"The first part returned HTTP {response.status_code}")
    bench.step = "Send the last part"
    response = send(1)
    check(response.status_code == 201, f"The last part returned HTTP {response.status_code}")
    check(response.json()["size"] == 2048, "The stored upload does not have the size of the file")
