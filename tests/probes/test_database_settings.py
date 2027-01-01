"""Compare saved database settings with connections on the disposable runner."""
from subprocess import CalledProcessError, TimeoutExpired
from time import monotonic
from urllib.parse import unquote

from ..bench import CheckFailed, check, docker, wait
from ..running import inspect
from .test_running_engines import PASSWORD, _client, _command, _create, _encoded, _redis, _url

OWNER = "bench_owner"
INITIAL = "bench_initial"
CHANGED = "bench_changed"


def _last_log(container):
    # Report a fixed description of the last line. Database logs can include credentials.
    try:
        output = docker("logs", "--tail", "1", container, logs=True)
    except (CalledProcessError, TimeoutExpired):
        return "unavailable"
    lines = output.splitlines()
    if not lines:
        return "empty"
    line = lines[-1].lower()
    for fragments, description in (
        (("ready for connections", "ready to accept connections"), "ready for connections"),
        (("shutdown complete", "shut down"), "shutdown completed"),
        (("address already in use", "could not bind", "failed listening"), "could not bind the listening port"),
        (("permission denied", "operation not permitted"), "permission denied"),
        (("configuration file", "config file", "unknown variable"), "configuration file or option message"),
        (("access denied", "authentication failed"), "authentication failed"),
        (("initializ", "init process"), "database initialization"),
        (("fatal", "[error]", "panic"), "database error"),
    ):
        if any(fragment in line for fragment in fragments):
            return description
    return "other message"


def _diagnostics(container):
    try:
        row = inspect(container)
    except TimeoutExpired:
        row = None
    status = row["State"] if row else {}
    state = status.get("Status") or "absent or unavailable"
    health = (status.get("Health") or {}).get("Status", "unavailable")
    listeners = "unavailable"
    if status.get("Running"):
        sockets = _command("exec", container, "cat", "/proc/net/tcp", "/proc/net/tcp6")
        if sockets is not None:
            ports = set()
            for entry in sockets.splitlines():
                fields = entry.split()
                if len(fields) > 3 and fields[3] == "0A" and ":" in fields[1]:
                    address, port = fields[1].split(":", 1)
                    if address != "0B00007F":  # Docker's internal DNS resolver.
                        ports.add(int(port, 16))
            listeners = ", ".join(str(port) for port in sorted(ports)) or "none"
    return (f"container state {state}, health {health}, exit code {status.get('ExitCode', 'unavailable')}, "
            f"restart count {row.get('RestartCount', 'unavailable') if row else 'unavailable'}, "
            f"TCP listening ports {listeners}, last log line: {_last_log(container)}")


def _until(deadline, probe, label, container):
    try:
        return wait(probe, label, max(1, int(deadline - monotonic())))
    except CheckFailed as error:
        raise CheckFailed(f"{error}. {_diagnostics(container)}") from None


def _start(bench, route, seconds):
    bench.step = "Start the configured database"
    deadline = monotonic() + seconds
    bench.api("POST", route + "/start", 200, {})
    return deadline


def _start_again(bench, route, container, deadline):
    # Wait for the first start to finish before requesting another operation.
    bench.step = "Wait for the database start to settle"
    _until(deadline, lambda: bench.api("GET", route)["status"].startswith("running"), "the running database status", container)
    bench.step = "Stop the database before starting it with the new settings"
    bench.api("POST", route + "/stop?docker_cleanup=false", 200, {})
    _until(monotonic() + 45, lambda: inspect(container) is None and bench.api("GET", route)["status"].startswith("exited"),
           "the database to stop", container)
    # Coolify can accept a start soon after another one and then drop it (#13176). Ask again.
    bench.step = "Start the database until its new container exists"
    for _ in range(6):
        check(bench.http.post(route + "/start").status_code in (200, 409), "The start of the stopped database was refused")
        try:
            wait(lambda: inspect(container) is not None, "the new database container", 25)
            break
        except CheckFailed:
            pass
    return monotonic() + 90


def _sql(container, engine, database, port=3306):
    return _command("exec", "-e", "MYSQL_PWD=" + PASSWORD, container, engine, "--protocol=TCP",
                    "--connect-timeout=2", "-h", "127.0.0.1", "-P", str(port), "-u", OWNER,
                    "-NBr", database, "-e", "SELECT DATABASE()")


def test_PRPF_58(bench):
    """Use the effective ClickHouse database name in the connection URL."""
    route, container = _create(bench, "clickhouse", clickhouse_admin_user=OWNER, clickhouse_admin_password=PASSWORD)
    bench.step = "Set the initial database through the ClickHouse environment settings"
    bench.api("POST", route + "/envs", 201, {"key": "CLICKHOUSE_DB", "value": CHANGED, "is_literal": True})
    deadline = _start(bench, route, 62)
    bench.step = "Connect to the database that the container initialized"
    _until(deadline, lambda: _command("exec", container, "clickhouse-client", "--host", "127.0.0.1",
                                     "--connect_timeout", "2", "--user", OWNER, "--password", PASSWORD,
                                     "--database", CHANGED, "--query", "SELECT currentDatabase()") == CHANGED,
           "a query in the configured ClickHouse database", container)
    bench.step = "Compare the advertised database with the database that answered"
    _, parsed = _url(bench, route, False, "clickhouse")
    actual = unquote(parsed.path.lstrip("/"))
    check(actual == CHANGED, "The ClickHouse URL names the default database" if actual == "default"
          else "The ClickHouse URL names a different database from the one configured")


def test_PRPF_59(bench):
    """Keep the MariaDB URL usable when the API changes the initial database after startup."""
    route, container = _create(bench, "mariadb", mariadb_user=OWNER, mariadb_password=PASSWORD,
                               mariadb_database=INITIAL)
    deadline = _start(bench, route, 150)
    bench.step = "Check that the initial MariaDB database works"
    _until(deadline, lambda: _sql(container, "mariadb", INITIAL) == INITIAL, "a query in the original MariaDB database", container)
    bench.step = "Change the initial database after MariaDB has initialized its data"
    status = bench.http.patch(route, json={"mariadb_database": CHANGED}).status_code
    if status in (409, 422):
        _, parsed = _url(bench, route, False, "mysql")
        check(unquote(parsed.path.lstrip("/")) == INITIAL, "A refused change still replaced the MariaDB database in the URL")
        return
    check(status == 200, f"The initial MariaDB database change returned HTTP {status}")
    deadline = _start_again(bench, route, container, deadline)
    bench.step = "Check the existing MariaDB database and the updated connection URL"
    _until(deadline, lambda: _sql(container, "mariadb", INITIAL) == INITIAL, "a query in the original database after startup", container)
    value, parsed = _url(bench, route, False, "mysql")
    destination = unquote(parsed.path.lstrip("/"))
    if destination == CHANGED:
        check(_sql(container, "mariadb", CHANGED) == CHANGED,
              "The API URL names the new MariaDB database, but only the original database accepts the query")
    check(_client("mariadb", container, value, parsed, False) == "1",
          "The MariaDB URL did not connect after the initial database edit")


def _mysql_port(bench, engine):
    route, container = _create(bench, engine, **{engine + "_user": OWNER, engine + "_password": PASSWORD,
                                               engine + "_database": INITIAL})
    deadline = _start(bench, route, 150)
    bench.step = "Check the original database listener"
    _until(deadline, lambda: _sql(container, engine, INITIAL) == INITIAL, "a query on the original port", container)
    bench.step = "Set a different private port in the custom configuration"
    bench.api("PATCH", route, 200, {engine + "_conf": _encoded("[mysqld]\nport=13306\n")})
    deadline = _start_again(bench, route, container, deadline)
    bench.step = "Check that the database answers on the port in its saved configuration"
    _until(deadline, lambda: _sql(container, engine, INITIAL, 13306) == INITIAL, "a query on the configured port", container)
    bench.step = "Compare the database connection URL with the working port"
    value, parsed = _url(bench, route, False, "mysql")
    check(parsed.port == 13306, "The database answers on port 13306, but the URL still uses port 3306"
          if parsed.port == 3306 else "The URL points to a different port from the working listener")
    check(_client(engine, container, value, parsed, False) == "1", "The URL uses the custom port but did not connect")


def test_PRPF_60(bench):
    """Use the custom MySQL listener in the connection URL after restarting."""
    _mysql_port(bench, "mysql")


def test_PRPF_61(bench):
    """Use the custom PostgreSQL listener in the connection URL after restarting."""
    route, container = _create(bench, "postgresql", postgres_user=OWNER, postgres_password=PASSWORD, postgres_db=INITIAL)

    def query(port):
        return _command("exec", container, "sh", "-ec",
                        'PGPASSWORD="$POSTGRES_PASSWORD" PGCONNECT_TIMEOUT=2 psql -XAtq -h 127.0.0.1 '
                        '-p "$1" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SHOW port"',
                        "query", str(port)) == str(port)

    deadline = _start(bench, route, 150)
    bench.step = "Check the original PostgreSQL listener"
    _until(deadline, lambda: query(5432), "a query on the original PostgreSQL port", container)
    bench.step = "Save a PostgreSQL configuration with port 5433"
    bench.api("PATCH", route, 200, {"postgres_conf": _encoded("port = 5433\n")})
    deadline = _start_again(bench, route, container, deadline)
    bench.step = "Check the configured PostgreSQL listener"
    _until(deadline, lambda: query(5433), "a query on the configured PostgreSQL port", container)
    bench.step = "Compare the PostgreSQL connection URL with the working port"
    _, parsed = _url(bench, route, False, "postgresql")
    check(parsed.port == 5433, "PostgreSQL answers on port 5433, but the URL still uses port 5432"
          if parsed.port == 5432 else "The PostgreSQL URL points to a different port from the working listener")


def test_PRPF_62(bench):
    """Use the custom MariaDB listener in the connection URL after restarting."""
    _mysql_port(bench, "mariadb")


def test_PRPF_63(bench):
    """Keep saved Redis data through a patch version upgrade."""
    update = "redis:7.4.7-alpine"
    route, container = _create(bench, "redis", redis_password=PASSWORD, image="redis:7.4.6-alpine")
    deadline = _start(bench, route, 150)
    bench.step = "Save a Redis record before the image upgrade"
    _until(deadline, lambda: _redis(container, "redis", "PING") == "PONG", "a Redis reply", container)
    check(_redis(container, "redis", "SET", "bench-version", "kept") == "OK", "Redis did not store the record")
    check(_redis(container, "redis", "SAVE") == "OK", "Redis did not save the record to its volume")
    bench.api("PATCH", route, 200, {"image": update})
    check(bench.api("GET", route).get("image") == update, "The API did not save the selected Redis image")
    deadline = _start_again(bench, route, container, deadline)
    bench.step = "Compare the Redis image and record after starting the new version"
    _until(deadline, lambda: _redis(container, "redis", "PING") == "PONG", "a reply after the Redis upgrade", container)
    row = inspect(container)
    check(row is not None and row["Config"]["Image"] == update, "The Redis container still uses the wrong image")
    check(_redis(container, "redis", "GET", "bench-version") == "kept", "The upgraded Redis container lost the saved record")


def test_PRPF_64(bench):
    """Restore the default KeyDB eviction policy without losing saved data."""
    config = "appendonly yes\nmaxmemory-policy volatile-ttl\n"
    route, container = _create(bench, "keydb", keydb_password=PASSWORD, keydb_conf=_encoded(config))
    deadline = _start(bench, route, 150)
    bench.step = "Read the custom KeyDB policy and save a record"
    _until(deadline, lambda: _redis(container, "keydb", "CONFIG", "GET", "maxmemory-policy") == "maxmemory-policy\nvolatile-ttl",
           "the custom KeyDB eviction policy", container)
    check(_redis(container, "keydb", "SET", "bench-config", "kept") == "OK", "KeyDB did not store the record")
    check(_redis(container, "keydb", "SAVE") == "OK", "KeyDB did not save the record to its volume")
    # An empty JSON string becomes null before validation. A base64 newline is valid blank configuration text.
    bench.api("PATCH", route, 200, {"keydb_conf": _encoded("\n")})
    deadline = _start_again(bench, route, container, deadline)
    bench.step = "Compare the KeyDB policy and record after clearing the configuration"
    _until(deadline, lambda: _redis(container, "keydb", "PING") == "PONG", "a reply after clearing the KeyDB configuration", container)
    check(_redis(container, "keydb", "CONFIG", "GET", "maxmemory-policy") == "maxmemory-policy\nnoeviction",
          "KeyDB did not restore the default eviction policy")
    check(_redis(container, "keydb", "GET", "bench-config") == "kept", "Clearing the KeyDB configuration lost the saved record")
