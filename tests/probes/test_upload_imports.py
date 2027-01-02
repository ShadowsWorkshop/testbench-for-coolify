"""Check import options and staged uploads on disposable runners.

The PHP import builder supports PostgreSQL, MySQL, MariaDB, MongoDB, SQLite
and InfluxDB (DatabaseImportCommandBuilder.php:312–331). Go also recognizes
Cassandra for a service database (databaseimport/commands.go:47–55,101–108).
The start definitions use the image USER unless the user overrides it. A
daemon's service account does not identify the default docker exec UID.
The Go Compose builder uses the image at dbstart/start.go:184–194.
PHP image settings and default exec UID:
- PostgreSQL: StartPostgresql.php:103, not known.
- MySQL: StartMysql.php:96, not known.
- MariaDB: StartMariadb.php:94, not known.
- MongoDB: StartMongodb.php:102, not known.
- InfluxDB: StartInfluxdb.php:43, not known.
- SQLite: StartSqlite.php:44, non-root from PRTE-13 evidence (draft 374).
Go Cassandra: no standalone default (databases/engines.go:41–60), UID not known.

Verified helpers: tests/bench.py:20,25,37,50; tests/running.py:23;
test_import_more.py:25,85; test_page_team_roles.py:72.
"""

from pathlib import Path
import re
from uuid import uuid4

import pytest

from ..bench import CheckFailed, check, name, open_screen, wait
from ..running import host
from .test_import_more import _file, _query
from .test_page_team_roles import dismiss_release

POSTGRES = "postgres:15.15-alpine"
MONGO = "mongo:7.0.28"
ACTIVE = {"queued", "pending", "in_progress", "running"}


def _create(bench, engine, image, **fields):
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = f"Create a standalone {engine} database"
    uuid = bench.api("POST", f"databases/{engine}", 201, {
        "project_uuid": project, "environment_uuid": environment, "server_uuid": server,
        "name": name(), "image": image, **fields,
    })["uuid"]
    return f"databases/{uuid}", uuid, f"/project/{project}/environment/{environment}/database/{uuid}"


def _start_database(bench, route):
    bench.step = "Start the database and wait for Coolify to show it running"
    bench.api("POST", route + "/start", 200, {})
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running database status", 45)


def _tail(result):
    output = str(result.get("output") or "no output")
    output = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", output)
    output = re.sub(r"\b\w+://\S+", "<redacted address>", output)
    output = re.sub(r"(?i)\b(password|token|secret)\s*[:=]\s*\S+", r"\1=<redacted>", output)
    return " ".join(output.split())[-110:]


def _restore_postgres(bench, route, sql, **fields):
    path = Path(_file(sql))
    try:
        job = bench.api("POST", route + "/imports", 202, {
            "source": "server", "path": str(path), **fields,
        })["id"]

        def terminal():
            row = bench.api("GET", f"{route}/imports/{job}")
            return row if row["status"] not in ACTIVE else None

        return wait(terminal, "the PostgreSQL import result", 22)
    finally:
        path.unlink(missing_ok=True)


def test_PRTE_17(bench, page):
    """Apply the MongoDB target if the import page offers a target field."""
    if bench.php:
        pytest.skip("The PHP MongoDB import page does not offer the Go restore target")
    route, _, path = _create(bench, "mongodb", MONGO, mongo_initdb_database="probe_data")
    _start_database(bench, route)
    dismiss_release(bench, page)
    bench.step = "Open the MongoDB backup import form"
    open_screen(page, path + "/backups")
    page.get_by_role("button", name="Import backup", exact=True).first.click(timeout=7000)
    dialog = page.get_by_role("dialog").filter(has_text="Backup source", visible=True).first
    dialog.wait_for(timeout=7000)
    dialog.get_by_role("button", name="Show import command", exact=True).click(timeout=5000)
    command = dialog.get_by_label("Import command", exact=True)
    check("mongorestore" in command.input_value(timeout=5000), "The MongoDB command preview is missing")
    target = dialog.get_by_label("Restore into database", exact=True)
    if not target.count():
        return  # A page without a target field makes no promise about remapping the database.

    bench.step = "Choose another MongoDB database and check the command preview"
    target.fill("prte_destination", timeout=3000)
    with page.expect_response(lambda reply: reply.request.method == "GET" and "dumpAll=" in reply.url,
                              timeout=7000):
        target.press("Tab", timeout=3000)
    check("prte_destination" in command.input_value(timeout=5000),
          "The MongoDB restore command ignores the database selected on the page")


def _two_chunks(bench, route, declared_extra=0):
    upload = str(uuid4())
    parts = [b"-- fixture\n", b"SELECT 1;\n"]
    declared = sum(map(len, parts)) + declared_extra
    endpoint = route + "/imports/uploads"
    for index, part in enumerate(parts):
        response = bench.http.post(endpoint, data={
            "upload_id": upload, "dzchunkindex": str(index), "dztotalchunkcount": "2",
            "dzchunksize": str(len(parts[0])), "dzchunkbyteoffset": str(index * len(parts[0])),
            "dztotalfilesize": str(declared),
        }, files={"file": ("backup.sql", part, "application/octet-stream")})
        if response.status_code != 200 or index == 1:
            return response


def test_PRTE_18(bench):
    """Reject a chunked backup whose assembled size is smaller than its declared size."""
    route, _, _ = _create(bench, "postgresql", POSTGRES)
    bench.step = "Upload two chunks with the correct total size as a control"
    control = _two_chunks(bench, route)
    check(control.status_code == 201 and control.json().get("size") == 21,
          f"The complete chunked upload did not pass the control check. HTTP {control.status_code}")
    bench.step = "Upload two chunks that end before the declared file size"
    short = _two_chunks(bench, route, declared_extra=24)
    check(short.status_code in {400, 422},
          f"The upload did not reject the truncated backup. HTTP {short.status_code}")


def _postgres_ready(container):
    try:
        return _query(container, "postgresql", "SELECT 1") == "1"
    except CheckFailed:
        return False


def test_PRTE_19(bench):
    """Leave no new PostgreSQL database after a failed replace into a missing target."""
    if bench.php:
        pytest.skip("The PHP tag does not support selecting and creating a PostgreSQL restore target")
    route, container, _ = _create(bench, "postgresql", POSTGRES)
    _start_database(bench, route)
    wait(lambda: _postgres_ready(container), "a PostgreSQL query over TCP", 12)
    ddl = "CREATE TABLE probe_data (marker TEXT);"
    _query(container, "postgresql", ddl + " INSERT INTO probe_data VALUES ('original')")
    options = {"create_database": True, "replace_existing": True}
    bench.step = "Restore a valid backup into a new database as a control"
    control = _restore_postgres(bench, route, ddl + " INSERT INTO probe_data VALUES ('restored');\n",
                                postgres_database="prte_control", **options)
    check(control["status"] == "finished", "Control restore failed: " + _tail(control))
    query = "SELECT marker FROM probe_data"
    check(_query(container, "postgresql", query, "prte_control") == "restored",
          "The valid backup did not reach the selected PostgreSQL database")
    exists = "SELECT count(*) FROM pg_database WHERE datname = 'prte_failed'"
    check(_query(container, "postgresql", exists) == "0", "The failure target already exists")

    bench.step = "Restore an SQL backup that fails into another missing database"
    failed = _restore_postgres(bench, route, ddl + " SELECT 1/0;\n",
                               postgres_database="prte_failed", **options)
    check(failed["status"] in {"failed", "error"} and "SQL restore failed" in str(failed.get("output")),
          "The restore did not reach the expected SQL failure: " + _tail(failed))
    check(_query(container, "postgresql", query) == "original", "The original database row changed")
    check(_query(container, "postgresql", exists) == "0",
          "The failed restore left the new PostgreSQL database behind: " + _tail(failed))
