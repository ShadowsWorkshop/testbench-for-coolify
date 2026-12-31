"""Check TLS, first start, limits and backups of databases that other probes do not reach."""
from urllib.parse import urlsplit

from ..bench import check, name, wait
from ..running import host, inspect
from ..workloads import healthy
from .test_running_backups import _backup_file, _restore, _schedule, _successful
from .test_running_engines import PASSWORD, _command, _create, _start, _ui_settings


def _shell(container, script):
    return _command("exec", container, "sh", "-ec", script)


def _shown_running(bench, route):
    bench.step = "Wait for the running status"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running status of the database", 150)


def _refused_or_starts(bench, field, value):
    """Save a limit that Docker cannot use, then start the database if Coolify accepted it."""
    route, container = _create(bench, "redis", redis_password=PASSWORD)
    bench.step = "Save a resource limit that Docker cannot use"
    reply = bench.http.patch(route, json={field: value})
    check(reply.status_code in (200, 422), "The limit change has an unexpected status")
    if reply.status_code == 422:
        return
    bench.step = "Start the database with the accepted limit"
    bench.api("POST", route + "/start", 200, {})

    def started():
        row = inspect(container)
        return bool(row and row["State"]["Running"])

    try:
        wait(started, "a running database", 90)
    except AssertionError:
        check(False, "Coolify accepted a limit that the database cannot start with")


def test_PRSD_01(bench):
    """Import a MongoDB backup into the same database while TLS is required."""
    route, container = _create(bench, "mongodb")
    bench.step = "Turn on required TLS"
    _ui_settings("mongodbs", container, enable_ssl="TRUE", ssl_mode="'require'")
    _start(bench, route, container)

    def mongo(script):
        return _shell(container, "mongosh --quiet --host 127.0.0.1 --tls --tlsAllowInvalidCertificates "
                      '--authenticationDatabase admin -u "$MONGO_INITDB_ROOT_USERNAME" '
                      f"-p \"$MONGO_INITDB_ROOT_PASSWORD\" --eval '{script}'")

    read = 'print(db.getSiblingDB("shop").items.findOne({_id: 1})?.value)'
    healthy(container)
    wait(lambda: mongo('db.getSiblingDB("shop").items.insertOne({_id: 1, value: "kept"})') is not None,
         "a write over TLS", 90)
    _shown_running(bench, route)
    schedule = _schedule(bench, route, databases_to_backup="shop")
    [row] = _successful(bench, schedule)
    path = _backup_file(row)
    bench.step = "Change the document and import the backup"
    check(mongo('db.getSiblingDB("shop").items.drop()') is not None, "The document could not be removed")
    _restore(bench, route, path, replace_existing=True)
    check(mongo(read) == "kept", "The import did not recover the document")


def test_PRSD_02(bench):
    """Start MongoDB with admin as the initial database without a failed first start."""
    route, container = _create(bench, "mongodb", mongo_initdb_database="admin")
    _start(bench, route, container)
    bench.step = "Wait for a healthy database and count its restarts"
    healthy(container)
    row = inspect(container)
    check(bool(row) and row["RestartCount"] == 0, "The first start failed and Docker restarted the database")


def test_PRSD_03(bench):
    """Refuse a memory limit that is not a size or start the database with it."""
    _refused_or_starts(bench, "limits_memory", "lots")


def test_PRSD_04(bench):
    """Refuse a memory swappiness above one hundred or start the database with it."""
    _refused_or_starts(bench, "limits_memory_swappiness", 500)


def test_PRSD_05(bench):
    """Refuse a SQLite backup of a file that the database does not list."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create a SQLite database with one file"
    data = dict(project_uuid=project, environment_name="production", server_uuid=server, name=name(),
                image="peakimages/sqlite:3.55.0-v0.4.0", sqlite_databases="app.db")
    route = "databases/" + bench.api("POST", "databases/sqlite", 201, data)["uuid"]
    bench.step = "Schedule a backup of another file"
    reply = bench.http.post(route + "/backups",
                            json={"frequency": "0 0 * * *", "enabled": False, "databases_to_backup": "other.db"})
    check(reply.status_code in (400, 422), "Coolify accepted a backup of a file that is not listed")


def test_PRSD_06(bench):
    """Back up a ClickHouse database that has its own admin user."""
    route, container = _create(bench, "clickhouse", clickhouse_admin_user="probe_admin",
                               clickhouse_admin_password=PASSWORD)
    _start(bench, route, container)
    bench.step = "Wait for the admin user to answer"
    wait(lambda: _shell(container, 'clickhouse-client --user "$CLICKHOUSE_USER" '
                        '--password "$CLICKHOUSE_PASSWORD" --query "SELECT 1"') == "1",
         "a reply for the admin user", 120)
    _shown_running(bench, route)
    schedule = _schedule(bench, route)
    [row] = _successful(bench, schedule)
    _backup_file(row)


def test_PRSD_07(bench):
    """Show TLS in the MariaDB connection URL when the server requires it."""
    route, container = _create(bench, "mariadb")
    bench.step = "Turn on TLS"
    _ui_settings("mariadbs", container, enable_ssl="TRUE")
    _start(bench, route, container)
    bench.step = "Wait for the server to require TLS"
    wait(lambda: _shell(container, 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb -u root -NBr '
                        '-e "SELECT @@require_secure_transport"') == "1", "a server that requires TLS", 120)
    bench.step = "Read the connection URL"
    value = bench.api("GET", route).get("internal_db_url") or ""
    check("ssl" in urlsplit(value).query, "The MariaDB URL does not show that TLS is required")
