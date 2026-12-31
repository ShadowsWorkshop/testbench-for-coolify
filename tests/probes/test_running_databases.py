import base64
import os
import socket
import subprocess
import time

from ci.security import postgres_query, sqlite_query

from ..bench import check, docker, wait
from ..running import database, inspect, running
from ..workloads import healthy

POSTGRES = "postgres:15.15-alpine"
REDIS = "redis:7.4.7-alpine"


def test_PRDB_01(bench):
    """Apply the memory limit of a started database."""
    _, container = database(bench, "postgresql", POSTGRES, limits_memory="256M")
    check(container["HostConfig"]["Memory"] == 256 * 1024 ** 2, "The container does not have the memory limit")


def _encoded(text):
    return base64.b64encode(text.encode()).decode()


def _started(bench, engine, image, **fields):
    """Create and start a database, then wait until it is healthy and Coolify shows it as running."""
    route, _ = database(bench, engine, image, **fields)
    uuid = route.split("/")[1]
    bench.step = f"Wait for healthy {engine}"
    healthy(uuid)
    # PHP never sets started_at, so read the status that both versions keep.
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), f"running status of {engine}", 150)
    return route, uuid


def _published(uuid):
    """Return the ports that the public proxy of a database publishes."""
    row = inspect(uuid + "-proxy")
    if not row or not row["State"]["Running"]:
        return set()
    return set(row["HostConfig"]["PortBindings"] or {})


def _proxy(bench, uuid, port):
    bench.step = "Wait for the public proxy"
    wait(lambda: _published(uuid) == {f"{port}/tcp"}, f"a public proxy on port {port}", 60)


def _query(container, script, *args):
    """Run a client in the container. Return None when the client fails."""
    try:
        return docker("exec", container, "sh", "-ec", script, "client", *args)
    except subprocess.CalledProcessError:
        return None


def _backup_runs(bench, route, schedule):
    rows = bench.api("GET", f"{route}/backups/{schedule}/executions")
    return None if not rows or any(row["status"] == "running" for row in rows) else rows


def _backup_now(bench, route, **fields):
    """Create a disabled schedule and run it once."""
    bench.step = "Run a local backup on demand"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "a running source database")
    data = dict(frequency="0 0 * * *", enabled=False, backup_now=True, save_s3=False) | fields
    return bench.api("POST", route + "/backups", 201, data)["uuid"]


def test_PRDB_02(bench):
    """Publish the new public port after a port change of a running public database."""
    route, uuid = _started(bench, "postgresql", POSTGRES, is_public=True, public_port=18210)
    _proxy(bench, uuid, 18210)
    bench.step = "Change the public port while the database is public"
    response = bench.http.request("PATCH", route, json={"public_port": 18211})
    check(response.status_code in (200, 400, 409, 422), f"Unexpected HTTP {response.status_code}")
    if response.status_code == 200:
        _proxy(bench, uuid, 18211)
    else:
        check(bench.api("GET", route)["public_port"] == 18210, "The refused change was saved")


def test_PRDB_03(bench):
    """Start the public proxy again when public access is turned on with the saved port."""
    route, uuid = _started(bench, "postgresql", POSTGRES, is_public=True, public_port=18212)
    _proxy(bench, uuid, 18212)
    bench.step = "Turn public access off"
    bench.api("PATCH", route, 200, {"is_public": False})
    wait(lambda: inspect(uuid + "-proxy") is None, "removal of the public proxy", 60)
    bench.step = "Turn public access on without sending the saved port again"
    bench.api("PATCH", route, 200, {"is_public": True})
    saved = bench.api("GET", route)
    check(saved["is_public"] and saved["public_port"] == 18212, "Public access was not saved")
    _proxy(bench, uuid, 18212)


def test_PRDB_04(bench):
    """Keep network access when a custom PostgreSQL configuration has a commented listen_addresses line."""
    config = "#listen_addresses = 'localhost'\nmax_connections = 111\n"
    _, uuid = _started(bench, "postgresql", POSTGRES, postgres_conf=_encoded(config))
    bench.step = "Read the custom setting over the loopback address"
    script = ('PGPASSWORD="$POSTGRES_PASSWORD" psql -h "$1" -U "$POSTGRES_USER" -d "$POSTGRES_DB" '
              '-XAtqc "SHOW max_connections"')
    wait(lambda: _query(uuid, script, "127.0.0.1") == "111", "the custom configuration in PostgreSQL", 30)
    bench.step = "Connect over the network address of the container"
    address = docker("container", "inspect", "-f",
                     "{{range .NetworkSettings.Networks}}{{println .IPAddress}}{{end}}", uuid).split()[0]
    check(_query(uuid, script, address) == "111", "PostgreSQL does not accept connections on its network address")


def test_PRDB_05(bench):
    """Back up a PostgreSQL database that has a custom port in its configuration."""
    route, uuid = _started(bench, "postgresql", POSTGRES, postgres_conf=_encoded("port = 5433\n"))
    bench.step = "Query PostgreSQL on the custom port"
    script = 'psql -p 5433 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -XAtqc "SHOW port"'
    wait(lambda: _query(uuid, script) == "5433", "PostgreSQL on the custom port", 30)
    schedule = _backup_now(bench, route)
    rows = wait(lambda: _backup_runs(bench, route, schedule), "a completed backup", 90)
    check(rows[0]["status"] == "success", "The backup of the database with a custom port did not succeed")


def test_PRDB_06(bench):
    """Forward the public port to a Redis that has a custom port in its configuration."""
    _, uuid = _started(bench, "redis", REDIS, redis_conf=_encoded("port 6390\n"), is_public=True,
                       public_port=18213)
    _proxy(bench, uuid, 18213)
    bench.step = "Send a PING through the public port"

    def answers():
        try:
            with socket.create_connection(("127.0.0.1", 18213), timeout=3) as connection:
                connection.sendall(b"PING\r\n")
                # Redis asks for the password, which proves that the request reached it.
                return connection.recv(64).startswith(b"-NOAUTH")
        except OSError:
            return False

    wait(answers, "a Redis reply on the public port", 30)


def test_PRDB_07(bench):
    """Use the Redis password of a custom configuration whatever the case of requirepass."""
    config = "RequirePass benchfromconfig7\n"
    _, uuid = _started(bench, "redis", REDIS, redis_password="benchfromfield7", redis_conf=_encoded(config))
    bench.step = "Log in with the password of the custom configuration"
    reply = _query(uuid, 'redis-cli --no-auth-warning -a "$1" ping', "benchfromconfig7")
    check(reply == "PONG", "Redis does not use the password of the custom configuration")


def test_PRDB_08(bench):
    """Keep only the newest local backup when the retention amount is one."""
    route, _ = _started(bench, "postgresql", POSTGRES)
    schedule = _backup_now(bench, route, database_backup_retention_amount_locally=1)
    first = wait(lambda: _backup_runs(bench, route, schedule), "the first backup", 90)
    check(len(first) == 1 and first[0]["status"] == "success", "The first backup did not succeed")
    bench.step = "Run the same backup again"
    time.sleep(5)  # The first job can still hold its lock, and a second job would then be dropped.
    bench.api("PATCH", f"{route}/backups/{schedule}", 200, {"backup_now": True})

    def replaced():
        rows = _backup_runs(bench, route, schedule)
        return rows and len(rows) == 1 and rows[0]["filename"] != first[0]["filename"] and rows

    rows = wait(replaced, "only the second backup", 90)
    check(rows[0]["status"] == "success", "The second backup did not succeed")


def test_PRDB_09(bench):
    """Apply changed health check settings to the container after a restart."""
    route, uuid = _started(bench, "redis", REDIS)
    previous = inspect(uuid)["Id"]
    bench.step = "Change the health check settings and restart"
    bench.api("PATCH", route, 200, {"health_check_interval": 7, "health_check_timeout": 3,
                                    "health_check_retries": 4, "health_check_start_period": 9})
    time.sleep(10)  # Coolify drops a restart just after a start. PRDB-10 covers that bug.
    bench.api("POST", route + "/restart", 200, {})
    check_of = running(bench, uuid, previous)["Config"]["Healthcheck"]
    second = 1_000_000_000
    check([check_of.get(key) for key in ("Interval", "Timeout", "Retries", "StartPeriod")]
          == [7 * second, 3 * second, 4, 9 * second], "The container does not have the health check settings")
    healthy(uuid)


def _skipped_start():
    """Say if Coolify dropped a start because the lock of the previous start was still held."""
    sql = "SELECT count(*) FROM activity_log WHERE description LIKE '%another start of this database is still running%'"
    rows = sqlite_query(sql) if os.environ["DATABASE"] == "sqlite" else postgres_query(sql, "coolify")
    return int(rows[0][0]) > 0


def test_PRDB_10(bench):
    """Replace the container after each accepted restart request."""
    route, uuid = _started(bench, "redis", REDIS)
    for attempt in range(1, 9):
        previous = inspect(uuid)["Id"]
        bench.step = f"Request restart {attempt} of 8"

        def accepted():
            status = bench.http.request("POST", route + "/restart", json={}).status_code
            check(status in (200, 409), f"Unexpected HTTP {status}")
            return status == 200

        wait(accepted, "an accepted restart request", 60)
        bench.step = f"Wait for the new container of restart {attempt}"
        end = time.monotonic() + 60
        while (row := inspect(uuid)) is None or row["Id"] == previous or not row["State"]["Running"]:
            state = "no container" if row is None else "the old container" if row["Id"] == previous else "a stopped container"
            if time.monotonic() >= end:
                record = "has" if _skipped_start() else "does not have"
                check(False, f"Coolify accepted the restart, but found {state} after 60s. "
                             f"Its record {record} a skipped start")
            time.sleep(0.5)
