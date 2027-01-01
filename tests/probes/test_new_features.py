"""Exercise recently added API behavior on disposable resources."""
import os
import re
import sqlite3
import subprocess
import time
from contextlib import contextmanager

from ci.security import postgres_query, sqlite_query

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded, queue
from ..running import host, inspect
from .test_compose_apps import COMPOSE, Repository, git_http, part


STACK = """services:
  web:
    image: nginx:1.29.4-alpine
  worker:
    image: nginx:1.29.4-alpine
"""
KEY = "TESTBENCH_PART_SCOPE"


def remove(bench, project, route=None, volume=None):
    step = bench.step
    if route:
        bench.step = "Delete the fixture resource and check Docker and API cleanup"
        uuid = route.split("/")[-1]
        bench.api("DELETE", route)
        bench.api("GET", route, 404)
        wait(lambda: not docker("ps", "-aq", "--filter", f"name={uuid}")
             and not docker("network", "ls", "-q", "--filter", f"name={uuid}")
             and not docker("volume", "ls", "-q", "--filter", f"name={uuid}"),
             "the fixture containers, networks and volumes to be removed", 18)
        if volume:
            def gone():
                try:
                    docker("volume", "inspect", volume)
                except subprocess.CalledProcessError:
                    return True
                return False

            wait(gone, "the database volume to be removed", 18)
    bench.step = "Delete the empty fixture project"
    bench.api("DELETE", f"projects/{project}")
    bench.api("GET", f"projects/{project}", 404)
    bench.step = step


@contextmanager
def resource(bench, kind, **fields):
    server = host(bench)
    project = bench.project()
    route = None
    try:
        env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
        bench.step = "Create the fixture resource"
        data = dict(project_uuid=project, environment_uuid=env, server_uuid=server, name=name()) | fields
        uuid = bench.api("POST", kind, 201, data)["uuid"]
        collection = kind.split("/")[0]
        route = f"{collection}/{uuid}"
        yield route, f"/project/{project}/environment/{env}/{collection.removesuffix('s')}/{uuid}"
    finally:
        remove(bench, project, route)


def test_PRFT_01(bench):
    """Create two named SQLite files and keep their data after a settings edit and a new start."""
    host(bench)
    project = bench.project()
    route = volume = None
    try:
        bench.step = "Create standalone SQLite with two named database files"
        data = dict(project_uuid=project, environment_name="production", server_uuid=bench.server,
                    name=name(), sqlite_databases="one.db,two.db")
        uuid = bench.api("POST", "databases/sqlite", 201, data)["uuid"]
        route = "databases/" + uuid
        bench.api("POST", route + "/start", 200, {})
        bench.step = "Find the SQLite data volume and write a row with sqlite3"
        def ready():
            row = inspect(uuid)
            return row if row and row["State"]["Running"] else None

        row = wait(ready, "the running SQLite container", 25)
        mount = next((item for item in row["Mounts"] if item["Destination"] == "/var/lib/sqlite"), None)
        check(mount is not None and mount.get("Name"), "SQLite has no named Docker data volume")
        volume = mount["Name"]
        docker("exec", uuid, "test", "-f", "/var/lib/sqlite/two.db")
        docker("exec", uuid, "sqlite3", "/var/lib/sqlite/one.db",
               "CREATE TABLE fixture (marker TEXT); INSERT INTO fixture VALUES ('saved');")
        bench.step = "Stop SQLite before changing the database files"
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "a running database in the API", 12)
        bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
        wait(lambda: not inspect(uuid) and bench.api("GET", route)["status"].startswith(("exited", "stopped")),
             "Docker removal and the stopped status in the API", 20)
        bench.step = "Add a third database file and reject a name with spaces"
        bench.api("PATCH", route, 200, {"sqlite_databases": "one.db,two.db,three.db"})
        bench.api("PATCH", route, 422, {"sqlite_databases": "bad file.db"})
        check(bench.api("GET", route)["sqlite_databases"] == "one.db,two.db,three.db",
              "The saved list differs after the invalid edit")
        bench.step = "Start SQLite and check the new file and existing row"
        bench.api("POST", route + "/start", 200, {})
        restarted = wait(ready, "the replacement SQLite container after the stop and edit", 25)
        check(restarted["Id"] != row["Id"], "The second start did not replace the first SQLite container")
        check("SQLITE_DATABASES=one.db,two.db,three.db" in restarted["Config"]["Env"],
              "The SQLite container received the old file list after the API saved the new one")
        def added():
            try:
                docker("exec", uuid, "test", "-f", "/var/lib/sqlite/three.db")
                return True
            except subprocess.CalledProcessError:
                return False

        wait(added, "the added SQLite file", 25)
        check(docker("exec", uuid, "sqlite3", "/var/lib/sqlite/one.db",
                     "SELECT marker FROM fixture;").strip() == "saved", "SQLite lost the row")
    finally:
        remove(bench, project, route, volume)


def scope(bench, route, method, services, status=201):
    data = dict(key=KEY, value="scoped", compose_services=services)
    if route.startswith("applications/"):
        data.update(is_runtime=True, is_buildtime=False, is_preview=False)
    return bench.api(method, route + "/envs", status, data)


def verify_scope(bench, route, parts, expected):
    bench.step = "Compare the saved scope with the environment in both containers"
    row = next((row for row in bench.api("GET", route + "/envs") if row["key"] == KEY), None)
    check(row and row.get("compose_services") == [expected], "The API did not retain the selected service")
    for part_name, container in parts.items():
        values = [env for env in container["Config"]["Env"] if env.startswith(KEY + "=")]
        check(values == ([KEY + "=scoped"] if part_name == expected else []),
              f"The scoped variable has the wrong availability in {part_name}")


def service_parts(bench, route):
    uuid = route.split("/")[-1]

    def running():
        parts = {part_name: inspect(f"{part_name}-{uuid}") for part_name in ("web", "worker")}
        return parts if all(row and row["State"]["Running"] for row in parts.values()) else None

    return wait(running, "both Compose service containers", 28)


def test_PRFT_02(bench):
    """Move a scoped variable between two Compose service containers."""
    with resource(bench, "services", docker_compose_raw=encoded(STACK)) as (route, _):
        bench.step = "Scope a variable to the web service"
        scope(bench, route, "POST", ["web"])
        bench.api("POST", route + "/start", 200, {})
        verify_scope(bench, route, service_parts(bench, route), "web")
        bench.step = "Move the variable to worker and reject an unknown service"
        scope(bench, route, "PATCH", ["worker"])
        scope(bench, route, "PATCH", ["missing-part"], 422)
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running service status", 12)
        bench.api("POST", route + "/restart", 200, {})
        uuid = route.split("/")[-1]

        def updated():
            row = inspect(f"worker-{uuid}")
            return row and KEY + "=scoped" in row["Config"]["Env"]

        wait(updated, "the scoped variable in the restarted worker", 25)
        verify_scope(bench, route, service_parts(bench, route), "worker")


def test_PRFT_03(bench, git_http, tmp_path):
    """Apply an edited Compose scope to the next deployment of a Git application."""
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: STACK})
    settings = dict(git_repository=repo.url, git_branch="main", build_pack="dockercompose",
                    docker_compose_location="/" + COMPOSE, is_git_shallow_clone_enabled=False,
                    instant_deploy=False, is_auto_deploy_enabled=False, autogenerate_domain=False)
    def deploy_compose(app):
        deployment = queue(bench, app)
        bench.step = "Wait for the Git Compose deployment"

        def terminal():
            status = bench.api("GET", f"deployments/{deployment}")["status"]
            return None if status in ("queued", "pending", "in_progress") else status

        check(wait(terminal, "a finished Git Compose deployment", 30) == "finished",
              "The Git Compose deployment did not finish successfully")

    with resource(bench, "applications/public", **settings) as (route, _):
        app = route.split("/")[-1]
        deploy_compose(app)
        bench.step = "Set the scope to web and check that the API saved it"
        scope(bench, route, "POST", ["web"])
        rows = bench.api("GET", route + "/envs")
        check(any(row["key"] == KEY and row.get("compose_services") == ["web"] for row in rows),
              "The API did not return the first scope")
        bench.step = "Move the variable to worker and reject an unknown service"
        scope(bench, route, "PATCH", ["worker"])
        scope(bench, route, "PATCH", ["missing-part"], 422)
        deploy_compose(app)
        verify_scope(bench, route, {label: part(bench, app, label) for label in ("web", "worker")}, "worker")


def test_PRFT_04(bench):
    """Edit a Gotify event setting and reject an invalid value without changing it."""
    route = "notifications/gotify"
    field = "deployment_success_gotify_notifications"
    bench.step = "Read Gotify settings"
    before = bench.api("GET", route)[field]
    try:
        bench.step = "Change the deployment success setting"
        bench.api("PATCH", route, 200, {field: not before})
        check(bench.api("GET", route)[field] == (not before), "The Gotify setting did not change")
        bench.step = "Reject an invalid Gotify event setting"
        bench.api("PATCH", route, 422, {field: "invalid"})
        check(bench.api("GET", route)[field] == (not before), "The invalid change altered the saved setting")
    finally:
        bench.api("PATCH", route, 200, {field: before})
        check(bench.api("GET", route)[field] == before, "The original Gotify setting was not restored")


def test_PRFT_05(bench):
    """Select server metric groups and reject an invalid time window or group."""
    route = f"servers/{host(bench)}/metrics"
    bench.step = "Read CPU and memory metrics"
    check(set(bench.api("GET", route + "?minutes=5&types=cpu,memory")) == {"cpu", "memory"},
          "The response does not contain the requested metric groups")
    bench.step = "Request only disk metrics"
    check(set(bench.api("GET", route + "?minutes=10&types=disk")) == {"disk"},
          "The response does not contain only disk metrics")
    bench.step = "Reject a zero-length window and an unknown metric group"
    bench.api("GET", route + "?minutes=0&types=cpu", 422)
    bench.api("GET", route + "?minutes=5&types=unknown", 422)


def test_PRFT_06(bench):
    """Use the Valkey default image and keep the last valid image after an invalid edit."""
    with resource(bench, "databases/redis") as (route, _):
        bench.step = "Check the default Redis-compatible image"
        original = bench.api("GET", route)["image"]
        check("valkey/valkey:" in original, "The default Redis-compatible image is not Valkey")
        bench.step = "Select an explicit Redis image and reject a name with spaces"
        image = "redis:7.4.7-alpine"
        bench.api("PATCH", route, 200, {"image": image})
        bench.api("PATCH", route, 422, {"image": "bad image"})
        check(bench.api("GET", route)["image"] == image, "The database did not retain the selected image")

def test_PRFT_07(bench):
    """Restore a SQLite backup into the selected file and leave the source file intact."""
    with resource(bench, "databases/sqlite", sqlite_databases="source.db,target.db") as (route, _):
        uuid = route.split("/")[-1]
        bench.step = "Start SQLite and write distinct data into two files"
        bench.api("POST", route + "/start", 200, {})
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running SQLite database", 22)

        def sql(file, statement):
            return docker("exec", uuid, "sqlite3", f"/var/lib/sqlite/{file}.db", statement)

        for file in ("source", "target"):
            sql(file, f"CREATE TABLE fixture (marker TEXT); INSERT INTO fixture VALUES ('{file}');")
        bench.step = "Back up only the source file"
        schedules = route + "/backups"
        data = dict(frequency="0 0 * * *", enabled=False, backup_now=True, save_s3=False,
                    databases_to_backup="source.db")
        schedule = schedules + "/" + bench.api("POST", schedules, 201, data)["uuid"]
        try:
            def backup():
                rows = bench.api("GET", schedule + "/executions")
                rows = rows["executions"] if isinstance(rows, dict) else rows
                if rows:
                    check(rows[0]["status"] != "failed", "SQLite reported a failed backup")
                    if rows[0]["status"] == "success":
                        return rows[0]["filename"]
                return None

            filename = wait(backup, "the local SQLite backup", 25)
            bench.step = "Restore the source backup into the target file"
            body = dict(source="server", path=filename, sqlite_database="target.db")
            activity = bench.api("POST", route + "/imports", 202, body)["id"]

            def imported():
                status = bench.api("GET", f"{route}/imports/{activity}")["status"]
                return None if status in ("queued", "pending", "running", "in_progress") else status

            check(wait(imported, "a completed SQLite import", 25) == "finished", "The SQLite import failed")
            check(sql("target", "SELECT marker FROM fixture;") == "source", "The target file kept its old data")
            check(sql("source", "SELECT marker FROM fixture;") == "source", "The restore changed the source file")
            bench.step = "Reject an import into a file outside the database configuration"
            bench.api("POST", route + "/imports", 422, body | {"sqlite_database": "missing.db"})
        finally:
            bench.api("DELETE", schedule)


def test_PRFT_08(bench):
    """Default an InfluxDB backup to its bucket and retain the last valid schedule."""
    bucket = "bench_bucket"
    with resource(bench, "databases/influxdb", influxdb_bucket=bucket) as (route, _):
        schedules = route + "/backups"
        bench.step = "Create a disabled backup schedule for the default bucket"
        uuid = bench.api("POST", schedules, 201, {"enabled": False, "frequency": "0 1 * * *"})["uuid"]
        schedule = f"{schedules}/{uuid}"

        def saved():
            rows = bench.api("GET", schedules)
            return next((row for row in rows if row["uuid"] == uuid), None)

        try:
            row = saved()
            check(row and row["databases_to_backup"] == bucket, "The schedule omitted the database bucket")
            bench.step = "Change the backup time and reject invalid cron syntax"
            bench.api("PATCH", schedule, 200, {"frequency": "0 2 * * *"})
            bench.api("PATCH", schedule, 422, {"frequency": "invalid"})
            check(saved()["frequency"] == "0 2 * * *", "The saved backup time differs after the invalid edit")
        finally:
            bench.api("DELETE", schedule)
        check(saved() is None, "The deleted backup schedule still appears in the API")


def test_PRFT_09(bench):
    """Use the release default PostgreSQL image and keep an explicit valid image after an invalid edit."""
    with resource(bench, "databases/postgresql") as (route, _):
        bench.step = "Read the image of a new PostgreSQL database"
        check(bench.api("GET", route)["image"] == "postgres:19-alpine",
              "The new database uses a different image from the release default")
        bench.step = "Set a specific PostgreSQL image and reject a malformed image name"
        image = "postgres:15.15-alpine"
        bench.api("PATCH", route, 200, {"image": image})
        bench.api("PATCH", route, 422, {"image": "bad image"})
        check(bench.api("GET", route)["image"] == image, "The explicit PostgreSQL image was not retained")


def test_PRFT_10(bench, git_http, tmp_path):
    """Deploy an included Compose service without injecting HOST and resolve its volume path variable."""
    repo = Repository(git_http, tmp_path / "checkout")
    stack = """include:
  - ./included.yml
services:
  web:
    image: nginx:1.29.4-alpine
"""
    included = """services:
  helper:
    image: nginx:1.29.4-alpine
    volumes:
      - "data:${DESTINATION:-/fixture}"
volumes:
  data:
"""
    repo.publish({COMPOSE: stack, "included.yml": included})
    settings = dict(git_repository=repo.url, git_branch="main", build_pack="dockercompose",
                    docker_compose_location="/" + COMPOSE, is_git_shallow_clone_enabled=False,
                    instant_deploy=False, is_auto_deploy_enabled=False, autogenerate_domain=False)
    with resource(bench, "applications/public", **settings) as (route, _):
        app = route.split("/")[-1]
        for edit, expected in ((False, "/fixture"), (True, "/changed")):
            if edit:
                bench.step = "Set the bind destination using an application variable"
                bench.api("POST", route + "/envs", 201, dict(key="DESTINATION", value=expected,
                                                            is_runtime=True, is_buildtime=False))
            deployment = queue(bench, app)

            def terminal():
                status = bench.api("GET", "deployments/" + deployment)["status"]
                return None if status in ("pending", "queued", "in_progress") else status

            bench.step = "Wait for the Compose deployment with the included service"
            check(wait(terminal, "the Compose deployment result", 32) == "finished",
                  "Coolify did not deploy the Compose file with an include")
            helper = part(bench, app, "helper")
            check(any(mount["Destination"] == expected for mount in helper["Mounts"]),
                  "Docker did not mount the volume at the resolved destination")
            check(not any(item.startswith("HOST=") for item in helper["Config"]["Env"]),
                  "Coolify injected HOST into a Compose service without that variable")

def start_activity(bench, uuid):
    """Read only the ID and fixed start-state labels from the disposable instance."""
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", uuid), "Unexpected fixture database ID")
    sql = f"""
        SELECT id,
            CASE
                WHEN description LIKE '%another start of this database is still running%' THEN 'start-lock-held'
                WHEN description LIKE '%a newer start of this database was requested%' THEN 'superseded'
                WHEN description LIKE '%queued start or restart waited too long%' THEN 'reservation-expired'
                WHEN description LIKE '%Database start could not be queued%' THEN 'enqueue-failed'
                WHEN properties->>'status' IN ('queued', 'in_progress', 'finished', 'failed')
                    THEN properties->>'status'
                ELSE 'unknown'
            END
        FROM activity_log
        WHERE properties->>'type_uuid' = '{uuid}'
            AND properties->>'operation' = 'database-start'
        ORDER BY id DESC LIMIT 1
    """
    try:
        use_sqlite = not bench.php and os.environ.get("DATABASE") == "sqlite"
        rows = sqlite_query(sql) if use_sqlite else postgres_query(sql, "coolify")
    except (subprocess.SubprocessError, sqlite3.Error):
        return None, "unavailable"
    if not rows:
        return 0, "no-activity"
    return int(rows[0][0]), rows[0][1]


def start_again(bench, engine, *, edit=False, delay=0):
    fields = ({"sqlite_databases": "one.db"} if engine == "sqlite"
              else {"image": "redis:7.4.7-alpine"})
    with resource(bench, f"databases/{engine}", **fields) as (route, _):
        uuid = route.split("/")[-1]

        def running():
            row = inspect(uuid)
            return row if row and row["State"]["Running"] else None

        def saved_status():
            response = bench.http.get(route)
            if response.status_code != 200:
                return "unavailable"
            status = str(response.json().get("status", "")).split(":")[0]
            if status in ("running", "stopped", "exited", "starting", "stopping", "restarting"):
                return status
            return "other"

        def report(response, before):
            after, state = start_activity(bench, uuid)
            if before is None or after is None:
                state = "unavailable"
            elif after <= before:
                state = "no-new-activity"
            return f"Start HTTP {response.status_code}, database state {saved_status()}, start activity {state}"

        bench.step = "Start the fixture database for the first time"
        first_response = bench.http.post(route + "/start", json={})
        if first_response.status_code != 200:
            raise CheckFailed(report(first_response, 0))
        try:
            old = wait(running, "the initial database container", 25)
            wait(lambda: saved_status() == "running", "the initial running state in the API", 15)
        except CheckFailed:
            raise CheckFailed(report(first_response, 0)) from None
        bench.step = "Stop the database and wait for Docker removal and the stopped API state"
        bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
        wait(lambda: not inspect(uuid) and saved_status() in ("exited", "stopped"),
             "Docker removal and the stopped database state", 20)
        if edit:
            bench.step = "Edit the SQLite file list while the database is stopped"
            bench.api("PATCH", route, 200, {"sqlite_databases": "one.db,two.db"})
            check(bench.api("GET", route)["sqlite_databases"] == "one.db,two.db",
                  "The API did not save the second SQLite file")
        before, _ = start_activity(bench, uuid)
        if delay:
            bench.step = "Wait 70 seconds after the SQLite file list edit"
            time.sleep(delay)
        bench.step = "Start the stopped database a second time"
        response = bench.http.post(route + "/start", json={})
        if response.status_code != 200:
            raise CheckFailed(report(response, before))
        try:
            replacement = wait(running, "the replacement database container", 25)
        except CheckFailed:
            raise CheckFailed(report(response, before)) from None
        check(replacement["Id"] != old["Id"], "The second start did not replace the first container")
        if edit:
            bench.step = "Check that the replacement SQLite container uses both files"
            if "SQLITE_DATABASES=one.db,two.db" not in replacement["Config"]["Env"]:
                raise CheckFailed("The replacement started with a different SQLite file list. "
                                  + report(response, before))

            def added():
                try:
                    docker("exec", uuid, "test", "-f", "/var/lib/sqlite/two.db")
                    return True
                except subprocess.CalledProcessError:
                    return False

            try:
                wait(added, "the second SQLite file", 8)
            except CheckFailed:
                raise CheckFailed("The replacement did not create the second SQLite file. "
                                  + report(response, before)) from None


def test_PRFT_11(bench):
    """Start SQLite again after a complete stop with no configuration edit."""
    start_again(bench, "sqlite")


def test_PRFT_12(bench):
    """Start SQLite again after editing the file list while the database is stopped."""
    start_again(bench, "sqlite", edit=True)


def test_PRFT_13(bench):
    """Start SQLite 70 seconds after editing the file list while the database is stopped."""
    start_again(bench, "sqlite", edit=True, delay=70)


def test_PRFT_14(bench):
    """Start Redis again after a complete stop with no configuration edit."""
    start_again(bench, "redis")
