import json

from ..bench import check, name, wait
from ..deployment import containers, create, deploy
from ..running import host, inspect
from .test_storage_backups import _valid_storage


def _application(bench):
    """Create an application that is not deployed. Return its project, route and environment."""
    host(bench)
    project, app, _, _ = create(bench)
    bench.step = "Find the environment"
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    return project, "applications/" + app, environment


def _export(bench, environment):
    bench.step = "Export the environment as coolify.json"
    document = bench.api("GET", f"environments/{environment}/config/export")
    check(len(document["resources"]) == 1, "The export does not hold the one resource of the environment")
    return document


def _entry(document):
    return next(iter(document["resources"].values()))


def _plan(bench, environment, document, what="the own export"):
    bench.step = "Plan the coolify.json file"
    response = bench.http.post(f"environments/{environment}/config/plan", json={"file": json.dumps(document)})
    check(response.status_code == 200, f"The plan refused {what} with HTTP {response.status_code}")
    return response.json()


def _changes(plan):
    """List the changes, without the adoption of the existing resources that every first export asks for."""
    return [change for change in plan["changes"] if change["kind"] != "import"]


def _unchanged(plan, after):
    check(not plan["errors"], f"The plan of {after} has errors")
    paths = sorted(f"{change['kind']} {change['path']}" for change in _changes(plan))
    check(not paths, f"The plan of {after} shows changes: {', '.join(paths[:5])}")


def _apply(bench, project, document):
    """Link the production environment of a project by its name, apply the file and wait for the result."""
    bench.step = "Link the environment to coolify.json"
    title = bench.api("GET", "projects/" + project)["name"]
    link = bench.api("POST", "config/links", 201, {"project": title, "environment": "production", "mode": "api",
                                                  "server_uuid": bench.server})["uuid"]
    bench.step = "Apply the coolify.json file"
    response = bench.http.post(f"config/links/{link}/apply", json={"file": json.dumps(document)})
    check(response.status_code in (200, 202), f"The apply returned HTTP {response.status_code}")
    revision = response.json()["uuid"]

    def finished():
        rows = bench.api("GET", f"config/links/{link}/revisions")
        status = next(row["status"] for row in rows if row["uuid"] == revision)
        return None if status in ("planned", "applying") else status

    status = wait(finished, "the end of the apply", 120)
    check(status == "applied", f"The apply ended with status {status}")


def _copy(bench, document):
    """Apply an exported file to the production environment of a new, empty project."""
    bench.step = "Create a second empty project"
    project = bench.project()
    document["environments"]["production"].pop("import", None)
    _entry(document).pop("env", None)  # Values are never exported, so the copy goes without variables.
    _apply(bench, project, document)


def _other(bench, kind, route):
    """Return the route of the copy, which has the same name as the source."""
    source = bench.api("GET", route)
    rows = [row for row in bench.api("GET", kind) if row["name"] == source["name"] and row["uuid"] != source["uuid"]]
    check(len(rows) == 1, "The second environment does not have one copy of the resource")
    return f"{kind}/{rows[0]['uuid']}"


def _task(bench, route, title, command):
    bench.step = "Add a scheduled task"
    bench.api("POST", route + "/scheduled-tasks", 201, {"name": title, "command": command, "frequency": "daily"})


def test_PRPC_01(bench):
    """Plan no change for an exported application whose name starts with x and a hyphen."""
    _, route, environment = _application(bench)
    bench.step = "Name the application"
    bench.api("PATCH", route, 200, {"name": "x-ray-" + name()})
    plan = _plan(bench, environment, _export(bench, environment))
    _unchanged(plan, "the own export")
    check(any(change["kind"] == "import" for change in plan["changes"]), "The plan does not see the application")


def test_PRPC_02(bench):
    """Plan no change for an exported scheduled task whose name starts with x and a hyphen."""
    _, route, environment = _application(bench)
    _task(bench, route, "x-report", "true")
    _unchanged(_plan(bench, environment, _export(bench, environment)), "the own export")


def test_PRPC_03(bench):
    """Copy both of two scheduled tasks with the same name to a second environment."""
    _, route, environment = _application(bench)
    for command in ("echo first", "echo second"):
        _task(bench, route, "bench-report", command)
    _copy(bench, _export(bench, environment))
    bench.step = "Read the scheduled tasks of the copy"
    commands = sorted(row["command"] for row in bench.api("GET", _other(bench, "applications", route) +
                                                          "/scheduled-tasks"))
    check(commands == ["echo first", "echo second"], f"The copy has {len(commands)} of 2 scheduled tasks")


def test_PRPC_04(bench):
    """Keep the host path of a host file mount in a copy made from coolify.json."""
    _, route, environment = _application(bench)
    bench.step = "Add a host file mount"
    bench.api("POST", route + "/storages", 201, {"type": "file", "mount_path": "/etc/bench-host",
                                                 "is_host_file": True, "fs_path": "/etc/hostname"})
    _copy(bench, _export(bench, environment))
    bench.step = "Read the file mount of the copy"
    rows = bench.api("GET", _other(bench, "applications", route) + "/storages")["file_storages"]
    check(len(rows) == 1 and rows[0]["mount_path"] == "/etc/bench-host", "The copy does not have the file mount")
    check(rows[0]["fs_path"] == "/etc/hostname", "The copy mounts another host path")


def test_PRPC_05(bench):
    """Keep both S3 destinations of a database backup in a copy made from coolify.json."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create a stopped database and two S3 storages"
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    route = "databases/" + bench.api("POST", "databases/postgresql", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server, name=name(),
        image="postgres:15.15-alpine"))["uuid"]
    # Only a validated storage can be a new destination on every build.
    storages = [_valid_storage(bench)[0] for _ in range(2)]
    bench.step = "Create a backup schedule with both storages"
    bench.api("POST", route + "/backups", 201, dict(frequency="0 3 * * *", enabled=False, save_s3=True,
                                                    s3_storage_uuids=storages))
    _copy(bench, _export(bench, environment))
    bench.step = "Read the backup of the copy"
    rows = bench.api("GET", _other(bench, "databases", route) + "/backups")
    check(len(rows) == 1, "The copy does not have one backup schedule")
    check(sorted(rows[0].get("s3_storage_uuids") or []) == sorted(storages), "The copy lost an S3 destination")


def test_PRPC_06(bench):
    """Plan no change after the apply of a tag that has capital letters."""
    project, _, environment = _application(bench)
    document = _export(bench, environment)
    _entry(document)["tags"] = ["Bench-" + name()]
    _apply(bench, project, document)
    _unchanged(_plan(bench, environment, document, "the applied file"), "the applied file")


def test_PRPC_07(bench):
    """Apply a null CPU share value of coolify.json as the default value."""
    project, route, environment = _application(bench)
    bench.step = "Set the CPU shares"
    bench.api("PATCH", route, 200, {"limits_cpu_shares": 2048})
    document = _export(bench, environment)
    _entry(document)["limits"]["cpu_shares"] = None
    check(not _plan(bench, environment, document, "the null value")["errors"], "The plan refused the null value")
    _apply(bench, project, document)
    bench.step = "Read the CPU shares"
    check(bench.api("GET", route)["limits_cpu_shares"] == 1024, "The CPU shares do not have the default value")


def test_PRPC_08(bench):
    """Report a clear error for a scheduled task that is written as text."""
    _, _, environment = _application(bench)
    document = _export(bench, environment)
    _entry(document)["scheduled_tasks"] = {"bench": "echo hello"}
    bench.step = "Plan an invalid file"
    response = bench.http.post(f"environments/{environment}/config/plan", json={"file": json.dumps(document)})
    check(response.status_code in (200, 422), f"The plan of an invalid file returned HTTP {response.status_code}")
    check(response.status_code == 422 or response.json()["errors"], "The plan accepted the invalid scheduled task")


def test_PRPC_09(bench):
    """Plan and apply exactly one changed memory limit."""
    project, route, environment = _application(bench)
    bench.step = "Set the first memory limit"
    bench.api("PATCH", route, 200, {"limits_memory": "128M"})
    document = _export(bench, environment)
    _entry(document)["limits"]["memory"] = "256M"
    plan = _plan(bench, environment, document, "the changed file")
    check(not plan["errors"], "The plan of the changed file has errors")
    check([change["path"] for change in _changes(plan)] == ["limits.memory"],
          "The plan does not show exactly the memory limit")
    _apply(bench, project, document)
    bench.step = "Read the applied limit"
    check(bench.api("GET", route)["limits_memory"] == "256M", "The memory limit was not saved")
    _unchanged(_plan(bench, environment, document, "the applied file"), "the applied file")
    uuid = route.split("/")[1]
    deploy(bench, uuid)
    bench.step = "Read the memory limit of the container"
    wait(lambda: [row["HostConfig"]["Memory"] for row in map(inspect, containers(uuid)) if row] ==
         [256 * 1024 ** 2], "a container with the new memory limit", 90)


def test_PRPC_10(bench):
    """Copy application settings to a second environment through coolify.json."""
    _, route, environment = _application(bench)
    settings = dict(description='bench "quoted" text, 1e3 (not a comment) & more', limits_memory="256M",
                    limits_cpus="0.5", limits_cpu_shares=512, health_check_enabled=True,
                    health_check_path="/index.html", health_check_interval=7, health_check_retries=4)
    bench.step = "Save the application settings"
    bench.api("PATCH", route, 200, settings)
    _copy(bench, _export(bench, environment))
    bench.step = "Compare the settings of the copy"
    row = bench.api("GET", _other(bench, "applications", route))
    lost = sorted(field for field, value in settings.items() if row.get(field) != value)
    check(not lost, f"The copy differs in {', '.join(lost)}")
