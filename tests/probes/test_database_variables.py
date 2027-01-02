"""Compare database variables used on first start with URLs and backup selection."""

from time import monotonic
from urllib.parse import unquote

from ..bench import CheckFailed, check, wait
from .test_import_more import _plain_backup_holds
from .test_running_backups import _backup_file, _executions, _query, _schedule
from .test_running_engines import IMAGES, _command, _create, _local, _postgres, _url


def _until(deadline, probe, label):
    try:
        return wait(probe, label, max(1, int(deadline - monotonic())))
    except CheckFailed as error:
        raise CheckFailed(f"Actual: {error}") from None


def _override(bench, route, key, value):
    rows = bench.api("GET", route + "/envs")
    method = "PATCH" if any(row.get("key") == key for row in rows) else "POST"
    bench.api(method, route + "/envs", 201, {"key": key, "value": value, "is_runtime": True, "is_literal": True})


def _public_pg(url):
    return _command("run", "--rm", "--pull=never", "--network", "host", "--env", "PGCONNECT_TIMEOUT=2",
                    "--entrypoint", "psql", IMAGES["postgresql"], url, "-XAtq", "-v", "ON_ERROR_STOP=1",
                    "-c", "SELECT current_user")


def test_PRPH_16(bench):
    """Use the login from POSTGRES_USER in both advertised PostgreSQL URLs."""
    saved, effective = "saved_probe_owner", "runtime_probe_owner"
    route, container = _create(bench, "postgresql", postgres_user=saved, postgres_db="runtime_probe")
    deadline = monotonic() + 53
    bench.step = "Set the PostgreSQL login variable before the first start"
    _override(bench, route, "POSTGRES_USER", effective)
    bench.api("PATCH", route, 200, {"is_public": True, "public_port": 18582})
    bench.api("POST", route + "/start", 200, {})
    bench.step = "Verify that PostgreSQL accepts the overridden login over TCP"
    _until(deadline, lambda: _postgres(container, "SELECT current_user") == effective, "the overridden PostgreSQL login")

    failures = []
    for public in (False, True):
        label = "public" if public else "internal"
        bench.step = f"Compare the working login with the {label} connection URL"
        value, parsed = _url(bench, route, public, "postgresql")
        if public:
            value, parsed = _local(value, parsed)
        credentials, _, endpoint = parsed.netloc.rpartition("@")
        _, _, password = credentials.partition(":")
        control = parsed._replace(netloc=f"{effective}:{password}@{endpoint}").geturl()

        def query(url):
            return _public_pg(url) if public else _postgres(container, "SELECT current_user", url)

        _until(deadline, lambda: query(control) == effective, f"a query through the {label} address with the effective login")
        if query(value) != effective:
            username = unquote(parsed.username or "")
            detail = "advertised the old login" if username == saved else "did not open a session with the effective login"
            failures.append(f"the {label} URL {detail}")
    check(not failures, "Expected both advertised URLs to log in. Actual: " + " and ".join(failures) + ".")


def test_PRPH_17(bench):
    """Back up the schema initialized by MYSQL_DATABASE when no schema is selected."""
    saved, effective = "saved_probe_schema", "runtime_probe_schema"
    route, container = _create(bench, "mysql", mysql_database=saved)
    deadline = monotonic() + 55
    bench.step = "Set the MySQL schema variable before the first start"
    _override(bench, route, "MYSQL_DATABASE", effective)
    bench.api("POST", route + "/start", 200, {})

    def connected_schema():
        try:
            return _query(container, "mysql", "SELECT DATABASE()") == effective
        except CheckFailed:
            return False

    bench.step = "Verify the initialized schema and write distinguishable data into both schemas"
    _until(deadline, connected_schema, "an authenticated query in the overridden schema")
    _query(container, "mysql", f"CREATE DATABASE IF NOT EXISTS {saved}")
    for schema, marker in ((effective, "active_schema_marker"), (saved, "saved_schema_marker")):
        _query(container, "mysql", f"CREATE TABLE probe_data (marker varchar(40)); INSERT INTO probe_data VALUES ('{marker}')", schema)
        check(_query(container, "mysql", "SELECT marker FROM probe_data", schema) == marker,
              "Actual: the fixture schema did not contain its marker")

    bench.step = "Verify a direct dump of the schema selected by MYSQL_DATABASE"
    dump = _command("exec", container, "sh", "-ec", 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -u root "$MYSQL_DATABASE"')
    check(dump is not None and "active_schema_marker" in dump and "saved_schema_marker" not in dump,
          "Actual: the control dump did not contain the data of the initialized schema")

    schedule = _schedule(bench, route, dump_all=False)
    bench.step = "Read the data in Coolify's backup with no schema selected"

    def finished():
        return next((row for row in _executions(bench, schedule) if row["status"] in ("success", "failed")), None)

    row = _until(deadline, finished, "a terminal MySQL backup execution")
    check(row["status"] == "success", "Actual: the default backup did not produce a successful execution")
    path = _backup_file(row)
    active = _plain_backup_holds(path, "active_schema_marker")
    old = _plain_backup_holds(path, "saved_schema_marker")
    detail = "the archive contains the schema from the saved setting" if old else "the archive omits the data of the initialized schema"
    check(active and not old, f"Expected the backup to contain the initialized schema. Actual: {detail}.")
