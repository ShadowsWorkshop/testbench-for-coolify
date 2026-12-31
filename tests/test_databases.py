import re
import subprocess

from .bench import CheckFailed, check, docker, name, wait
from .workloads import healthy, postgres, remove


def mysql(container, sql):
    try:
        return docker("exec", container, "sh", "-ec",
                      'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -h 127.0.0.1 -u root '
                      '--connect-timeout=3 --batch --skip-column-names "$MYSQL_DATABASE" -e "$1"',
                      "mysql", sql, logs=True)
    except subprocess.CalledProcessError as error:
        # Publish only the client error number. Never retry a write.
        match = re.search(r"ERROR ([0-9]+)", error.output)
        if not match:
            raise
        if sql == "SELECT 1" and match[1] in ("2003", "2006", "2013"):
            return None
        raise CheckFailed(f"MySQL error {match[1]}") from None


def mysql_ready(container):
    # Coolify's localhost ping can reach the temporary socket-only initialization server.
    wait(lambda: mysql(container, "SELECT 1") == "1", "MySQL to accept TCP queries", 60)


def redis(container, *args):
    return docker("exec", container, "sh", "-ec",
                  'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --raw -e "$@"', "redis-cli", *args)


def persistence(bench, engine, image, client):
    project = bench.project()
    bench.step = f"Create and start {engine}"
    data = dict(project_uuid=project, environment_name="production", server_uuid=bench.server,
                image=image, name=name())
    uuid = bench.api("POST", "databases/" + engine, 201, data)["uuid"]
    route = "databases/" + uuid
    bench.api("POST", route + "/start", 200, {})
    started = healthy(uuid)
    # Docker can be healthy while Coolify's start worker still holds its lock.
    wait(lambda: bench.api("GET", route)["started_at"], f"Coolify to record {engine} startup")
    if engine == "mysql":
        mysql_ready(uuid)

    marker = name()
    bench.step = f"Write and verify {engine} marker"
    if engine == "redis":
        check(client(uuid, "SET", "bench", marker) == "OK", "Redis did not acknowledge SET")
        query = ("GET", "bench")
    else:
        client(uuid, "CREATE TABLE bench (marker VARCHAR(64) NOT NULL)")
        client(uuid, f"INSERT INTO bench VALUES ('{marker}')")
        query = ("SELECT marker FROM bench",)
    check(client(uuid, *query) == marker, f"{engine} marker missing before restart")

    bench.step = f"Restart {engine} and verify the original marker"
    bench.api("POST", route + "/restart", 200, {})
    healthy(uuid, previous=started)
    if engine == "mysql":
        mysql_ready(uuid)
    check(client(uuid, *query) == marker, f"{engine} marker lost on restart")
    remove(bench, project, route, [uuid])


def test_DB_01(bench):
    persistence(bench, "postgresql", "postgres:15.15-alpine", postgres)


def test_DB_04(bench):
    persistence(bench, "mysql", "mysql:8.4.7", mysql)


def test_DB_05(bench):
    persistence(bench, "redis", "redis:7.4.7-alpine", redis)
