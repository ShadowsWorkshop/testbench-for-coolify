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


def start_database(bench, engine, image):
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
    return project, uuid, route, started


def persistence(bench, engine, image, client):
    project, uuid, route, started = start_database(bench, engine, image)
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


def backup_and_restore(bench, engine, image, client):
    project, source, route, _ = start_database(bench, engine, image)
    bench.step = f"Write two rows before the {engine} backup"
    query = "SELECT marker FROM bench ORDER BY id"
    original, second, later = name(), name(), name()
    snapshot = original + "\n" + second
    client(source, "CREATE TABLE bench (id INTEGER PRIMARY KEY, marker VARCHAR(64) NOT NULL)")
    client(source, f"INSERT INTO bench VALUES (1, '{original}'), (2, '{second}')")
    check(client(source, query) == snapshot, "Unexpected source rows before backup")

    bench.step = f"Run a one-time {engine} backup on the server"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running source database")
    schedule = bench.api("POST", route + "/backups", 201, dict(
        frequency="0 0 * * *", enabled=False, backup_now=True, dump_all=False, save_s3=False))
    executions = f"{route}/backups/{schedule['uuid']}/executions"

    def backup_file():
        rows = bench.api("GET", executions)
        check(len(rows) <= 1, "One manual request produced multiple backup executions")
        if not rows or rows[0]["status"] == "running":
            return None
        row = rows[0]
        check(row["status"] == "success", f"Backup ended with {row['status']}")
        path = row.get("filename") or ""
        check((row.get("size") or 0) > 0 and path.startswith("/data/coolify/backups/databases/")
              and ".." not in path.split("/") and source in path.split("/")[-2],
              "Backup has no data or belongs to another database")
        return path

    path = wait(backup_file, "one completed backup", 180)
    bench.step = "Change the source after the snapshot"
    client(source, f"UPDATE bench SET marker = '{later}' WHERE id = 1")
    changed = later + "\n" + second
    check(client(source, query) == changed, "Post-backup edit did not persist")

    other, target, destination, _ = start_database(bench, engine, image)
    bench.step = f"Import the backup into a fresh {engine} instance"
    check(target != source, "Restore target is the source")
    check(client(target, "SELECT COUNT(*) FROM information_schema.tables WHERE table_name='bench'") == "0",
          "Target already contains the test table")
    wait(lambda: bench.api("GET", destination)["status"].startswith("running"), "running target database")
    activity = bench.api("POST", destination + "/imports", 202, dict(source="server", path=path))
    check(activity["status"] == "queued", "Import was not queued")

    def imported():
        row = bench.api("GET", f"{destination}/imports/{activity['id']}")
        check(row["id"] == activity["id"], "Wrong import activity")
        if row["status"] in ("queued", "in_progress"):
            return False
        check(row["status"] == "finished" and row["exit_code"] == 0,
              f"Import ended with {row['status']} and exit code {row['exit_code']}")
        return True

    wait(imported, "successful database import", 240)
    bench.step = f"Compare the restored {engine} rows with the snapshot and the edited source"
    check(client(target, query) == snapshot, "Restored data differs from the backup")
    check(client(source, query) == changed, "Import changed the source database")
    check(len(bench.api("GET", executions)) == 1, "Unexpected additional backup execution")
    remove(bench, other, destination, [target])
    remove(bench, project, route, [source])


def test_DB_06(bench):
    backup_and_restore(bench, "postgresql", "postgres:15.15-alpine", postgres)


def test_DB_07(bench):
    backup_and_restore(bench, "mysql", "mysql:8.4.7", mysql)
