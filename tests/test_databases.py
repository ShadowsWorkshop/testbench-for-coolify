from .bench import check, docker, name
from .workloads import healthy, postgres, remove


def mysql(container, sql):
    return docker("exec", container, "sh", "-ec",
                  'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -h 127.0.0.1 -u root '
                  '--batch --skip-column-names "$MYSQL_DATABASE" -e "$1"', "mysql", sql)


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
    check(client(uuid, *query) == marker, f"{engine} marker lost on restart")
    remove(bench, project, route, [uuid])


def test_DB_01(bench):
    persistence(bench, "postgresql", "postgres:15.15-alpine", postgres)


def test_DB_04(bench):
    persistence(bench, "mysql", "mysql:8.4.7", mysql)


def test_DB_05(bench):
    persistence(bench, "redis", "redis:7.4.7-alpine", redis)
