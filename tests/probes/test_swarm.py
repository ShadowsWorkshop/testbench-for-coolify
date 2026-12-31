import json
import os
import re
import subprocess

import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded, queue
from ..running import IMAGE, host, inspect, running, serves


def docker_checked(message, *args, logs=False):
    try:
        return docker(*args, logs=logs)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed(message) from None


def mark_swarm_manager(server):
    # Neither public server update route accepts these two fields. Use the same settings as the UI.
    check(re.fullmatch(r"[A-Za-z0-9_-]+", server), "Invalid server fixture ID")
    sql = (
        "UPDATE server_settings SET is_swarm_manager = TRUE, is_swarm_worker = FALSE "
        f"WHERE server_id = (SELECT id FROM servers WHERE uuid = '{server}') RETURNING server_id"
    )
    if os.environ["DATABASE"] == "sqlite":
        # The backup CLI used by sqlite_query reads a snapshot. Update the live database here.
        script = ("import sqlite3, sys\n"
                  "with sqlite3.connect(sys.argv[1], timeout=10) as db:\n"
                  "    rows = db.execute(sys.argv[2]).fetchall()\n"
                  "print(len(rows))\n")
        try:
            result = subprocess.run(["sudo", "-n", "python3", "-c", script,
                                     "/data/coolify/sqlite/coolify.sqlite", sql],
                                    capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            raise CheckFailed("Could not set the Swarm manager in SQLite") from None
        check(result.returncode == 0 and result.stdout.strip() == b"1",
              "Could not set the Swarm manager in SQLite")
    else:
        result = docker_checked("Could not set the Swarm manager in PostgreSQL", "exec", "coolify-db",
                                "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", "coolify",
                                "-d", "coolify", "-c", sql)
        check(result.isdecimal(), "Could not set the Swarm manager in PostgreSQL")


@pytest.fixture(scope="session")
def swarm(instance):
    bench = instance
    server = host(bench)
    bench.step = "Initialize the runner's one-node Docker Swarm"

    def manager_state():
        return docker_checked("Could not read the Docker Swarm state", "info", "--format",
                              "{{.Swarm.LocalNodeState}}/{{.Swarm.ControlAvailable}}")

    if manager_state() == "inactive/false":
        docker_checked("Could not initialize the runner Docker Swarm", "swarm", "init",
                       "--advertise-addr", "127.0.0.1")
    wait(lambda: manager_state() == "active/true", "an active Docker Swarm manager", 30)

    bench.step = "Mark the localhost server as a Swarm manager in Coolify"
    mark_swarm_manager(server)
    server_route = f"servers/{server}"
    route = server_route + "/destinations"
    network = "coolify-overlay"

    bench.step = "Create and verify the attachable Swarm overlay"
    networks = docker_checked("Could not list Docker networks", "network", "ls", "--format", "{{.Name}}")
    if network not in networks.splitlines():
        docker_checked("Could not create the Swarm destination overlay", "network", "create",
                       "--driver", "overlay", "--attachable", network)
    driver = docker_checked("Could not inspect the Swarm destination overlay", "network", "inspect",
                            network, "--format", "{{.Driver}}/{{.Attachable}}")
    check(driver == "overlay/true", "The Swarm destination needs an attachable overlay")

    bench.step = "Register the overlay as a Swarm destination in Coolify"
    destination = next((item for item in bench.api("GET", route)
                        if item.get("type") == "swarm" and item.get("network") == network), None)
    if destination is None:
        destination = bench.api("POST", route, 201, {"network": network, "type": "swarm"})
    check(destination.get("type") == "swarm", "Coolify did not register a Swarm destination")

    bench.step = "Validate the Swarm manager through Coolify"
    bench.api("POST", server_route + "/validate", 201, {})

    def usable():
        settings = bench.api("GET", server_route)["settings"]
        return settings["is_usable"] and settings["is_reachable"]

    wait(usable, "the Swarm manager to be reachable and usable in Coolify", 90)
    return server, destination


def app_on_swarm(bench, swarm, *, replicas=1, constraint=None, port=None, image=IMAGE, stable_name=False):
    bench.step = "Create an API configuration for a one-node Swarm application"
    server, destination = swarm
    resource = name()
    link = bench.api("POST", "config/links", 201, {
        "project": name(), "environment": "production", "mode": "api", "server_uuid": server,
        "destination_uuid": destination["uuid"],
    })["uuid"]
    image_name, tag = image.rsplit(":", 1)
    swarm_spec = {"replicas": replicas}
    if constraint:
        swarm_spec["placement_constraints"] = f"placement:\n  constraints:\n    - {constraint}\n"
    definition = {
        "type": "application", "name": resource, "server": "localhost",
        "destination": destination["network"], "build": {"pack": "dockerimage"},
        "image": {"name": image_name, "tag": tag}, "ports": {"exposes": "8080"},
        "settings": {"is_swarm_only_worker_nodes": False, "is_auto_deploy_enabled": False,
                     "is_consistent_container_name_enabled": stable_name},
        "swarm": swarm_spec,
    }
    if port:
        definition["ports"]["mappings"] = f"{port}:8080"
    document = {"version": 1, "resources": {resource: definition},
                "environments": {"production": {"branch": "main"}}}
    bench.step = "Apply the Swarm app settings through Project Config"
    result = bench.api("POST", f"config/links/{link}/apply", 202, {"file": json.dumps(document)})
    check(result.get("status") == "applied", "Project Config did not apply the application settings")
    bench.step = "Read the created Swarm application"
    apps = bench.api("GET", "applications")
    app = next((item["uuid"] for item in apps if item["name"] == resource), None)
    check(app, "The applied configuration did not create the application")
    set_env(bench, app, "TEST_MARKER", resource)
    return app, resource


def set_env(bench, app, key, value, *, update=False, literal=False):
    bench.step = "Save a runtime variable for the Swarm task"
    bench.api("PATCH" if update else "POST", f"applications/{app}/envs", 201, {
        "key": key, "value": value, "is_runtime": True, "is_buildtime": False, "is_literal": literal,
    })


def deploy(bench, app, *, restart=False):
    deployment = queue(bench, app, restart=restart)
    bench.step = "Wait for the Swarm deployment request to finish"

    def terminal():
        state = bench.api("GET", "deployments/" + deployment)["status"]
        return state if state not in ("queued", "in_progress") else None

    return wait(terminal, "a completed Swarm deployment request", 120)


def deploy_ok(bench, app, *, restart=False):
    check(deploy(bench, app, restart=restart) == "finished", "The Swarm deployment request did not finish successfully")


def service_ids(app):
    return docker_checked("Could not list the Swarm application services", "service", "ls", "-q",
                          "--filter", f"label=com.docker.stack.namespace={app}").splitlines()


def stack_service(bench, app):
    bench.step = "Find the application service in the Swarm stack"
    try:
        ids = wait(lambda: rows if len(rows := service_ids(app)) == 1 else None,
                   "one service in the application stack", 45)
    except CheckFailed:
        ids = service_ids(app)
        check(ids, "The application stack has no Swarm service")
        check(len(ids) == 1, "The application stack still has multiple Swarm services")
    return ids[0]


def service_spec(service):
    output = docker_checked("Could not inspect the Swarm service", "service", "inspect", service,
                            "--format", "{{json .Spec}}")
    return json.loads(output)


def tasks(bench, service, *, count=1, previous=None):
    bench.step = "Wait for running tasks of the Swarm service"

    def ready():
        ids = docker_checked("Could not list the running Swarm task containers", "ps", "-q",
                             "--filter", f"label=com.docker.swarm.service.id={service}").splitlines()
        if len(ids) != count:
            return None
        containers = [inspect(item) for item in ids]
        if all(row and row["State"]["Running"] and row["Id"] != previous for row in containers):
            return containers
        return None

    return wait(ready, "the requested running Swarm tasks", 90)


def read_env(task, key):
    return dict(item.partition("=")[::2] for item in task["Config"]["Env"]).get(key)


def app_running(bench, app):
    bench.step = "Wait for the API to report the Swarm application running"
    wait(lambda: bench.api("GET", f"applications/{app}")["status"].startswith("running"),
         "the running Swarm application status", 60)


def test_PRSW_01(bench, swarm):
    """Serve HTTP through a published Swarm port and remove the stack on stop."""
    app, marker = app_on_swarm(bench, swarm, port=18830)
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    tasks(bench, service)
    serves(bench, 18830, marker)
    app_running(bench, app)
    bench.step = "Stop the Swarm application"
    bench.api("POST", f"applications/{app}/stop", 200, {"docker_cleanup": False})
    bench.step = "Check that the stack and its service are removed"
    wait(lambda: not service_ids(app), "the application stack to be removed", 45)
    wait(lambda: app not in docker_checked("Could not list the Swarm stacks", "stack", "ls",
                                           "--format", "{{.Name}}").splitlines(),
         "the application stack to disappear from Docker", 30)


def test_PRSW_02(bench, swarm):
    """Preserve quotes and dollar signs in a literal Swarm runtime variable."""
    app, _ = app_on_swarm(bench, swarm)
    value = 'alpha "$PRSW_UNSET" \\ beta # end'
    set_env(bench, app, "PRSW_LITERAL", value, literal=True)
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    [task] = tasks(bench, service)
    bench.step = "Compare the literal runtime value in the actual task"
    check(read_env(task, "PRSW_LITERAL") == value, "The Swarm task changed the literal runtime value")


def test_PRSW_03(bench, swarm):
    """Apply two Swarm replicas and report the application as running."""
    app, _ = app_on_swarm(bench, swarm, replicas=2)
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    bench.step = "Read the replica count from the Swarm service spec"
    check(service_spec(service)["Mode"]["Replicated"]["Replicas"] == 2,
          "The Swarm service spec did not request two replicas")
    tasks(bench, service, count=2)
    app_running(bench, app)


def test_PRSW_04(bench, swarm):
    """Keep data in the persistent volume after a replacement Swarm task starts."""
    app, _ = app_on_swarm(bench, swarm)
    bench.step = "Add a persistent volume to the Swarm application"
    bench.api("POST", f"applications/{app}/storages", 201,
              {"type": "persistent", "name": "probe", "mount_path": "/probe"})
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    [old] = tasks(bench, service)
    bench.step = "Write fixture data into the mounted volume"
    check(any(mount["Destination"] == "/probe" and mount["Type"] == "volume" for mount in old["Mounts"]),
          "The first Swarm task did not mount the persistent volume")
    docker_checked("Could not write the volume fixture", "exec", old["Id"],
                   "sh", "-c", "echo retained > /probe/marker")
    set_env(bench, app, "TEST_MARKER", "second-revision", update=True)
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    [new] = tasks(bench, service, previous=old["Id"])
    bench.step = "Read the data from the replacement task"
    check(read_env(new, "TEST_MARKER") == "second-revision", "The replacement task did not apply the new configuration")
    check(docker_checked("Could not read the retained volume fixture", "exec", new["Id"],
                         "cat", "/probe/marker") == "retained", "The replacement task lost persistent volume data")


def test_PRSW_05(bench, swarm):
    """Apply the configured health check and resource settings to the Swarm task spec."""
    app, _ = app_on_swarm(bench, swarm)
    bench.step = "Save the application's health check and resource settings"
    bench.api("PATCH", f"applications/{app}", 200, {
        "health_check_enabled": True, "health_check_type": "cmd",
        "health_check_command": "test -f /tmp/index.html", "health_check_interval": 3,
        "health_check_timeout": 2, "health_check_retries": 4, "health_check_start_period": 7,
        "limits_cpus": "0.25", "limits_memory": "96m", "limits_memory_reservation": "32m",
    })
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    bench.step = "Read the health check from Docker's task spec"
    template = service_spec(service)["TaskTemplate"]
    config = template["ContainerSpec"].get("Healthcheck", {})
    check(config.get("Test") == ["CMD-SHELL", "test -f /tmp/index.html"], "The Swarm health check command differs")
    for field, expected in (("Interval", 3_000_000_000), ("Timeout", 2_000_000_000),
                            ("Retries", 4), ("StartPeriod", 7_000_000_000)):
        check(config.get(field) == expected, f"The Swarm health check did not preserve {field}")
    bench.step = "Read the task resource limits and reservations from Swarm"
    resources = template.get("Resources", {})
    limits = resources.get("Limits", {})
    check(limits.get("NanoCPUs") == 250_000_000, "The Swarm spec lost the fractional CPU limit")
    check(limits.get("MemoryBytes") == 96 * 1024 * 1024, "The Swarm spec lost the memory limit")
    reservations = resources.get("Reservations", {})
    check(reservations.get("MemoryBytes") == 32 * 1024 * 1024,
          "The Swarm spec did not preserve the separate memory reservation")


def test_PRSW_06(bench, swarm):
    """Serve a regular Compose service assigned to the Swarm manager destination."""
    server, destination = swarm
    marker = name()
    project = bench.project()
    bench.step = "Create a regular Compose service on the manager destination"
    raw = f"""services:
  web:
    image: {IMAGE}
    environment:
      TEST_MARKER: {marker}
    ports: ['18833:8080']
"""
    service = bench.api("POST", "services", 201, {
        "project_uuid": project, "environment_name": "production", "server_uuid": server,
        "destination_uuid": destination["uuid"], "name": name(), "docker_compose_raw": encoded(raw),
    })["uuid"]
    bench.step = "Start the Compose service on the manager"
    bench.api("POST", f"services/{service}/start", 200, {})
    running(bench, f"web-{service}")
    serves(bench, 18833, marker)


def test_PRSW_07(bench, swarm):
    """Place a task on the manager when the configuration explicitly selects managers."""
    constraint = "node.role == manager"
    app, _ = app_on_swarm(bench, swarm, constraint=constraint)
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    bench.step = "Read the task placement rules from Swarm"
    constraints = service_spec(service)["TaskTemplate"].get("Placement", {}).get("Constraints", [])
    check(constraint in constraints, "The manager placement constraint did not reach Swarm")
    check("node.role == worker" not in constraints, "A worker constraint overrides the manager placement")
    tasks(bench, service)


def test_PRSW_08(bench, swarm):
    """Put custom labels on the Swarm service spec."""
    app, _ = app_on_swarm(bench, swarm)
    bench.step = "Save a custom label on the application"
    bench.api("PATCH", f"applications/{app}", 200, {
        "is_container_label_readonly_enabled": False, "custom_labels": encoded("org.testbench.swarm=probe"),
    })
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    bench.step = "Read labels from the Swarm service spec"
    check(service_spec(service).get("Labels", {}).get("org.testbench.swarm") == "probe",
          "The custom label is missing from the Swarm service labels")


def test_PRSW_09(bench, swarm):
    """Replace the task when the Docker image tag changes."""
    app, _ = app_on_swarm(bench, swarm, image="redis:6.2.7-alpine")
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    [old] = tasks(bench, service)
    bench.step = "Save a new tag for the existing image"
    bench.api("PATCH", f"applications/{app}", 200, {"docker_registry_image_tag": "7.4.7-alpine"})
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    [new] = tasks(bench, service, previous=old["Id"])
    bench.step = "Confirm the new tag and image are in use"
    image = new["Config"]["Image"].split("@", 1)[0]
    check(image.endswith("/redis:7.4.7-alpine") or image == "redis:7.4.7-alpine",
          "The replacement task does not use the requested image tag")
    check(new["Image"] != old["Image"], "The replacement task still runs the old image")


def test_PRSW_10(bench, swarm):
    """Keep the original Swarm service and task after a bad image tag."""
    app, marker = app_on_swarm(bench, swarm, port=18831, stable_name=True)
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    [old] = tasks(bench, service)
    serves(bench, 18831, marker)
    expected_image = service_spec(service)["TaskTemplate"]["ContainerSpec"]["Image"]
    bench.step = "Save a nonexistent tag in the runner registry"
    bench.api("PATCH", f"applications/{app}", 200, {"docker_registry_image_tag": "99999.0.0"})
    deploy(bench, app)
    bench.step = "Check that the bad image did not replace the live service spec"
    wait(lambda: service_spec(service)["TaskTemplate"]["ContainerSpec"]["Image"] == expected_image,
         "the original image in the live Swarm service specification", 45)
    current = inspect(old["Id"])
    check(current and current["State"]["Running"], "The bad image tag stopped the original task")
    serves(bench, 18831, marker)


def test_PRSW_11(bench, swarm):
    """Restart a Swarm application by replacing its running task."""
    app, _ = app_on_swarm(bench, swarm, stable_name=True)
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    [old] = tasks(bench, service)
    app_running(bench, app)
    deploy_ok(bench, app, restart=True)
    check(stack_service(bench, app) == service, "Restart did not preserve the Swarm service identity")
    tasks(bench, service, previous=old["Id"])


def test_PRSW_12(bench, swarm):
    """Read the log from a running Swarm application through the API."""
    app, marker = app_on_swarm(bench, swarm, port=18832)
    deploy_ok(bench, app)
    service = stack_service(bench, app)
    [task] = tasks(bench, service)
    serves(bench, 18832, marker)
    bench.step = "Confirm that Docker has logged the fixture request"
    wait(lambda: "GET / HTTP" in docker_checked("Could not read the Swarm task log",
                                                "logs", "--tail", "20", task["Id"], logs=True),
         "the fixture request in the Docker task log", 30)
    bench.step = "Read the Swarm application log through Coolify"
    row = bench.api("GET", f"applications/{app}/logs?lines=20")
    check("GET / HTTP" in str(row.get("logs", "")), "The API omitted the request logged by the Swarm task")
