"""Exercise recently added API behavior on disposable resources."""
import subprocess
from contextlib import contextmanager

from ..bench import check, docker, name, wait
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
        bench.api("POST", route + "/stop", 200, {})
        wait(lambda: not ready(), "the stopped SQLite container", 15)
        bench.step = "Add a third database file and reject a name with spaces"
        bench.api("PATCH", route, 200, {"sqlite_databases": "one.db,two.db,three.db"})
        bench.api("PATCH", route, 422, {"sqlite_databases": "bad file.db"})
        check(bench.api("GET", route)["sqlite_databases"] == "one.db,two.db,three.db",
              "The saved list differs after the invalid edit")
        bench.step = "Start SQLite and check the new file and existing row"
        bench.api("POST", route + "/start", 200, {})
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
