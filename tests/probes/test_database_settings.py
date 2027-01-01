"""Compare saved database settings with connections on the disposable runner."""
from time import monotonic
from urllib.parse import unquote

from ..bench import check, wait
from ..running import inspect
from .test_running_engines import PASSWORD, _client, _command, _create, _encoded, _url

OWNER = "bench_owner"
INITIAL = "bench_initial"
CHANGED = "bench_changed"


def _until(deadline, probe, label):
    return wait(probe, label, max(1, int(deadline - monotonic())))


def _start(bench, route):
    bench.step = "Start the configured database"
    bench.api("POST", route + "/start", 200, {})


def _start_again(bench, route, container, deadline):
    # Wait for the first start to finish before requesting another operation.
    bench.step = "Wait for the database start to settle"
    _until(deadline, lambda: bench.api("GET", route)["status"].startswith("running"), "the running database status")
    bench.step = "Stop the database before starting it with the new settings"
    bench.api("POST", route + "/stop", 200, {})
    _until(deadline, lambda: inspect(container) is None and bench.api("GET", route)["status"].startswith("exited"),
           "the database to stop")
    _start(bench, route)


def _sql(container, engine, database, port=3306):
    return _command("exec", "-e", "MYSQL_PWD=" + PASSWORD, container, engine, "--protocol=TCP",
                    "--connect-timeout=2", "-h", "127.0.0.1", "-P", str(port), "-u", OWNER,
                    "-NBr", database, "-e", "SELECT DATABASE()")


def test_PRPF_58(bench):
    """Use the effective ClickHouse database name in the connection URL."""
    route, container = _create(bench, "clickhouse", clickhouse_admin_user=OWNER, clickhouse_admin_password=PASSWORD)
    bench.step = "Set the initial database through the ClickHouse environment settings"
    bench.api("POST", route + "/envs", 201, {"key": "CLICKHOUSE_DB", "value": CHANGED, "is_literal": True})
    deadline = monotonic() + 62
    _start(bench, route)
    bench.step = "Connect to the database that the container initialized"
    _until(deadline, lambda: _command("exec", container, "clickhouse-client", "--host", "127.0.0.1",
                                     "--connect_timeout", "2", "--user", OWNER, "--password", PASSWORD,
                                     "--database", CHANGED, "--query", "SELECT currentDatabase()") == CHANGED,
           "a query in the configured ClickHouse database")
    bench.step = "Compare the advertised database with the database that answered"
    _, parsed = _url(bench, route, False, "clickhouse")
    actual = unquote(parsed.path.lstrip("/"))
    check(actual == CHANGED, "The ClickHouse URL names the default database" if actual == "default"
          else "The ClickHouse URL names a different database from the one configured")


def test_PRPF_59(bench):
    """Keep the MariaDB URL usable when the API changes the initial database after startup."""
    route, container = _create(bench, "mariadb", mariadb_user=OWNER, mariadb_password=PASSWORD,
                               mariadb_database=INITIAL)
    deadline = monotonic() + 62
    _start(bench, route)
    bench.step = "Check that the initial MariaDB database works"
    _until(deadline, lambda: _sql(container, "mariadb", INITIAL) == INITIAL, "a query in the original MariaDB database")
    bench.step = "Change the initial database after MariaDB has initialized its data"
    status = bench.http.patch(route, json={"mariadb_database": CHANGED}).status_code
    if status in (409, 422):
        _, parsed = _url(bench, route, False, "mysql")
        check(unquote(parsed.path.lstrip("/")) == INITIAL, "A refused change still replaced the MariaDB database in the URL")
        return
    check(status == 200, f"The initial MariaDB database change returned HTTP {status}")
    _start_again(bench, route, container, deadline)
    bench.step = "Check the existing MariaDB database and the updated connection URL"
    _until(deadline, lambda: _sql(container, "mariadb", INITIAL) == INITIAL, "a query in the original database after startup")
    value, parsed = _url(bench, route, False, "mysql")
    destination = unquote(parsed.path.lstrip("/"))
    if destination == CHANGED:
        check(_sql(container, "mariadb", CHANGED) == CHANGED,
              "The API URL names the new MariaDB database, but only the original database accepts the query")
    check(_client("mariadb", container, value, parsed, False) == "1",
          "The MariaDB URL did not connect after the initial database edit")


def test_PRPF_60(bench):
    """Use the custom MySQL listener in the connection URL after restarting."""
    route, container = _create(bench, "mysql", mysql_user=OWNER, mysql_password=PASSWORD, mysql_database=INITIAL)
    deadline = monotonic() + 62
    _start(bench, route)
    bench.step = "Check the original MySQL listener"
    _until(deadline, lambda: _sql(container, "mysql", INITIAL) == INITIAL, "a query on the original MySQL port")
    bench.step = "Set a different private MySQL port in the custom configuration"
    bench.api("PATCH", route, 200, {"mysql_conf": _encoded("[mysqld]\nport=13306\n")})
    _start_again(bench, route, container, deadline)
    bench.step = "Check that MySQL answers on the port in its saved configuration"
    _until(deadline, lambda: _sql(container, "mysql", INITIAL, 13306) == INITIAL, "a query on the configured MySQL port")
    bench.step = "Compare the MySQL connection URL with the working port"
    value, parsed = _url(bench, route, False, "mysql")
    check(parsed.port == 13306, "MySQL answers on port 13306, but the connection URL still uses port 3306"
          if parsed.port == 3306 else "The MySQL URL points to a different port from its working listener")
    check(_client("mysql", container, value, parsed, False) == "1", "The MySQL URL uses the custom port but did not connect")
