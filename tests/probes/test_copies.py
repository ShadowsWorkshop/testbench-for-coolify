import base64
import secrets

from ..bench import check, name


COMPOSE = "services:\n  web:\n    image: nginx:alpine\n"
FLAGS = ("value", "is_literal", "is_multiline", "is_shown_once", "comment")
APP_FLAGS = FLAGS + ("is_runtime", "is_buildtime")


def _encoded(text):
    return base64.b64encode(text.encode()).decode()


def _payload(bench, **fields):
    project = bench.project()
    bench.step = "Find the localhost server"
    server = next(s["uuid"] for s in bench.api("GET", "servers") if s["name"] == "localhost")
    return dict(project_uuid=project, environment_name="production", server_uuid=server, name=name(),
                instant_deploy=False) | fields


def _app(bench, **fields):
    data = _payload(bench, docker_registry_image_name="localhost:5000/testbench", docker_registry_image_tag="1",
                    ports_exposes="8080", autogenerate_domain=False) | fields
    bench.step = "Create a stopped Docker image application"
    return "applications/" + bench.api("POST", "applications/dockerimage", 201, data)["uuid"]


def _mariadb(bench, **fields):
    data = _payload(bench, **fields)
    bench.step = "Create a stopped MariaDB database"
    return "databases/" + bench.api("POST", "databases/mariadb", 201, data)["uuid"]


def _service(bench):
    data = _payload(bench, docker_compose_raw=_encoded(COMPOSE))
    bench.step = "Create a stopped service"
    return "services/" + bench.api("POST", "services", 201, data)["uuid"]


def _clone(bench, route):
    bench.step = "Find the Docker destination"
    server = next(s["uuid"] for s in bench.api("GET", "servers") if s["name"] == "localhost")
    destination = bench.api("GET", f"servers/{server}/destinations")[0]["uuid"]
    bench.step = "Clone the stopped resource"
    created = bench.api("POST", route + "/clone", 201, {"destination_uuid": destination})
    return route.split("/")[0] + "/" + created["uuid"]


def _value(row, field):
    # Application settings can be nested or at the top level.
    source = row if field in row else row.get("settings") or {}
    check(field in source, f"Expected {field} in the response, field missing")
    return source[field]


def _same(original, copy, fields, subject="The copy"):
    changed = [field for field in fields if _value(original, field) != _value(copy, field)]
    check(not changed, f"{subject} changed {', '.join(changed)}")


def _child(bench, service):
    bench.step = "Find the service application"
    rows = bench.api("GET", service + "/applications")
    check(len(rows) == 1, "Expected one service application")
    return rows[0]


def _storage(bench, route, mount_path, **fields):
    data = dict(type="persistent", name=name(), mount_path=mount_path) | fields
    bench.step = "Create a persistent storage"
    return bench.api("POST", route + "/storages", 201, data)


def _mounted(bench, route, mount_path):
    rows = bench.api("GET", route + "/storages")["persistent_storages"]
    return [row for row in rows if row["mount_path"] == mount_path]


def _variables(bench, route, key):
    return [row for row in bench.api("GET", route + "/envs") if row["key"] == key]


def test_PCPY_01(bench):
    """Keep zero and disabled application settings in a clone."""
    route = _app(bench)
    fields = dict(description="0", limits_memory="0", limits_cpus="0", limits_cpu_shares=0,
                  limits_memory_swappiness=0, health_check_enabled=False, health_check_start_period=0,
                  is_force_https_enabled=False)
    bench.step = "Save zero and disabled settings"
    bench.api("PATCH", route, 200, fields)
    original = bench.api("GET", route)
    copy = _clone(bench, route)
    bench.step = "Compare the settings of the copy"
    _same(original, bench.api("GET", copy), fields)


def test_PCPY_02(bench):
    """Keep production and preview variable values, flags and comments in an application clone."""
    route = _app(bench)
    bench.step = "Create a variable and change its preview value"
    bench.api("POST", route + "/envs", 201, dict(
        key="BENCH_FLAGS", value="0", is_literal=True, is_shown_once=False, is_runtime=False,
        is_buildtime=True, comment="0"))
    bench.api("PATCH", route + "/envs", 201, dict(
        key="BENCH_FLAGS", value="preview", is_preview=True, is_literal=False, is_runtime=True,
        is_buildtime=False, comment="preview comment"))
    original = {row["is_preview"]: row for row in _variables(bench, route, "BENCH_FLAGS")}
    check(set(original) == {False, True}, "Expected a production and a preview variable")
    copy = _clone(bench, route)
    bench.step = "Compare the variables of the copy"
    rows = _variables(bench, copy, "BENCH_FLAGS")
    check(len(rows) == 2 and {row["is_preview"] for row in rows} == {False, True},
          "The copy does not have one production and one preview variable")
    for row in rows:
        _same(original[row["is_preview"]], row, APP_FLAGS, "The copied variable")


def test_PCPY_03(bench):
    """Keep every setting of a disabled scheduled task in an application clone."""
    route = _app(bench)
    task = dict(name="0", command="0", frequency="0 3 * * *", container="0", timeout=1, use_shell=False,
                enabled=False)
    bench.step = "Create a disabled scheduled task"
    bench.api("POST", route + "/scheduled-tasks", 201, task)
    copy = _clone(bench, route)
    bench.step = "Compare the scheduled task of the copy"
    rows = bench.api("GET", copy + "/scheduled-tasks")
    check(len(rows) == 1, "The copy does not have exactly one scheduled task")
    _same(task, rows[0], task, "The copied task")


def test_PCPY_04(bench):
    """Clone an application with two renamed volumes that share the last part of their names."""
    route = _app(bench)
    for mount in ("/first", "/second"):
        storage = _storage(bench, route, mount)
        bench.step = "Rename the persistent storage"
        bench.api("PATCH", route + "/storages", 200,
                  {"type": "persistent", "uuid": storage["uuid"], "name": name() + "-data"})
    copy = _clone(bench, route)
    bench.step = "Compare the volume names of the copy"
    rows = bench.api("GET", copy + "/storages")["persistent_storages"]
    check(sorted(row["mount_path"] for row in rows) == ["/first", "/second"], "The copy lost a storage")
    check(len({row["name"] for row in rows}) == 2, "Two storages of the copy use the same volume")


def test_PCPY_05(bench):
    """Do not restore a deleted default variable in an application clone."""
    data = _payload(bench, git_repository="https://probe.invalid/bench/repository", git_branch="main",
                    build_pack="nixpacks", ports_exposes="8080", autogenerate_domain=False)
    bench.step = "Create a stopped Nixpacks application"
    route = "applications/" + bench.api("POST", "applications/public", 201, data)["uuid"]
    rows = _variables(bench, route, "NIXPACKS_NODE_VERSION")
    check(rows, "The default variable is missing on the new application")
    bench.step = "Delete the default variable"
    for row in rows:
        # Deleting one of the two rows may delete the other one too.
        if any(left["uuid"] == row["uuid"] for left in _variables(bench, route, row["key"])):
            bench.api("DELETE", f"{route}/envs/{row['uuid']}")
    check(not _variables(bench, route, "NIXPACKS_NODE_VERSION"), "The default variable was not deleted")
    copy = _clone(bench, route)
    bench.step = "Check the variables of the copy"
    check(not _variables(bench, copy, "NIXPACKS_NODE_VERSION"), "The copy has a variable the original deleted")


def test_PCPY_06(bench):
    """Keep the volume backup schedule of a storage in an application clone."""
    route = _app(bench)
    storage = _storage(bench, route, "/bench")
    bench.step = "Create a disabled volume backup schedule"
    response = bench.http.request("PUT", f"{route}/storages/{storage['uuid']}/backups",
                                  json={"frequency": "0 3 * * *", "enabled": False})
    check(response.status_code in (200, 201), f"Expected HTTP 200 or 201, got {response.status_code}")
    bench.api("GET", f"{route}/storages/{storage['uuid']}/backups/executions")
    copy = _clone(bench, route)
    bench.step = "Find the backup schedule of the copied storage"
    rows = _mounted(bench, copy, "/bench")
    check(len(rows) == 1, "The copy lost the storage")
    bench.api("GET", f"{copy}/storages/{rows[0]['uuid']}/backups/executions")


def test_PCPY_07(bench):
    """Do not give the clone of an application with manual labels the domain of the original."""
    route = _app(bench, domains=f"http://{name()}.invalid")
    bench.step = "Turn off managed container labels"
    bench.api("PATCH", route, 200, {"is_container_label_readonly_enabled": False})
    domain = bench.api("GET", route)["fqdn"]
    check(domain, "The original has no domain")
    copy = _clone(bench, route)
    bench.step = "Compare the domains"
    check(bench.api("GET", copy).get("fqdn") != domain, "The copy and the original use the same domain")


def test_PCPY_08(bench):
    """Keep database settings, configuration, credentials and tags in a MariaDB clone."""
    tag = name()
    route = _mariadb(bench, description="0", limits_memory="0", limits_cpus="0", limits_cpu_shares=0,
                     limits_memory_swappiness=0, public_port_timeout=1, mariadb_user="bench_user",
                     mariadb_database="bench_db", mariadb_password="Bench" + secrets.token_hex(12),
                     mariadb_conf=_encoded("[mysqld]\nmax_connections = 111\n"), tags=[tag])
    original = bench.api("GET", route)
    copy = _clone(bench, route)
    bench.step = "Compare the settings of the copy"
    _same(original, bench.api("GET", copy), (
        "description", "image", "limits_memory", "limits_cpus", "limits_cpu_shares", "limits_memory_swappiness",
        "public_port_timeout", "mariadb_user", "mariadb_database", "mariadb_password", "mariadb_root_password",
        "mariadb_conf"))
    bench.step = "Compare the tags of the copy"
    check([row["name"] for row in bench.api("GET", copy + "/tags")] == [tag], "The copy lost the tag")


def test_PCPY_09(bench):
    """Keep variable values, flags and comments in a database clone."""
    route = _mariadb(bench)
    bench.step = "Create a database variable"
    bench.api("POST", route + "/envs", 201, dict(
        key="BENCH_FLAGS", value="0", is_literal=True, is_multiline=True, is_shown_once=False, comment="0"))
    original = _variables(bench, route, "BENCH_FLAGS")[0]
    copy = _clone(bench, route)
    bench.step = "Compare the variable of the copy"
    rows = _variables(bench, copy, "BENCH_FLAGS")
    check(len(rows) == 1, "The copy does not have exactly one variable")
    _same(original, rows[0], FLAGS, "The copied variable")


def test_PCPY_10(bench):
    """Do not clone a public database onto the public port of the original."""
    port = 20000 + secrets.randbelow(40000)
    route = _mariadb(bench, is_public=True, public_port=port)
    copy = _clone(bench, route)
    bench.step = "Check the public port of the copy"
    row = bench.api("GET", copy)
    check(not (row["is_public"] and row["public_port"] == port), "Two public databases use the same port")


def test_PCPY_11(bench):
    """Keep the settings of a service application in a service clone."""
    route = _service(bench)
    child = _child(bench, route)
    fields = dict(human_name="Bench web", description="0", exclude_from_status=True, is_gzip_enabled=False,
                  is_stripprefix_enabled=False)
    bench.step = "Change the service application settings"
    bench.api("PATCH", f"{route}/applications/{child['uuid']}", 200, fields)
    original = _child(bench, route)
    copy = _clone(bench, route)
    _same(original, _child(bench, copy), fields)


def test_PCPY_12(bench):
    """Keep a persistent storage added to a service application in a service clone."""
    route = _service(bench)
    child = _child(bench, route)
    _storage(bench, route, "/bench", resource_uuid=child["uuid"])
    check(len(_mounted(bench, route, "/bench")) == 1, "The added storage is missing on the original")
    copy = _clone(bench, route)
    bench.step = "Find the storage of the copy"
    check(len(_mounted(bench, copy, "/bench")) == 1, "The copy lost the added storage")


def test_PCPY_13(bench):
    """Keep variable values, flags and comments in a service clone."""
    route = _service(bench)
    bench.step = "Create a service variable"
    bench.api("POST", route + "/envs", 201, dict(
        key="BENCH_FLAGS", value="0", is_literal=True, is_multiline=True, is_shown_once=False, comment="0"))
    original = _variables(bench, route, "BENCH_FLAGS")[0]
    copy = _clone(bench, route)
    bench.step = "Compare the variable of the copy"
    rows = _variables(bench, copy, "BENCH_FLAGS")
    check(len(rows) == 1, "The copy does not have exactly one variable")
    _same(original, rows[0], FLAGS, "The copied variable")


def test_PCPY_14(bench):
    """Require a public port when creating a public database, as an update does."""
    data = _payload(bench, is_public=True)
    bench.step = "Create a public MariaDB database without a public port"
    bench.api("POST", "databases/mariadb", 422, data)


def test_PCPY_15(bench):
    """Keep MariaDB configuration, credentials and limits after a description edit."""
    route = _mariadb(bench, limits_memory="0", limits_memory_swappiness=0, public_port_timeout=1,
                     mariadb_user="bench_user", mariadb_database="bench_db",
                     mariadb_conf=_encoded("[mysqld]\nmax_connections = 111\n"))
    original = bench.api("GET", route)
    bench.step = "Change only the description"
    bench.api("PATCH", route, 200, {"description": "0"})
    bench.step = "Compare the other settings"
    row = bench.api("GET", route)
    check(row["description"] == "0", "The description was not saved")
    _same(original, row, (
        "name", "image", "limits_memory", "limits_memory_swappiness", "public_port_timeout", "mariadb_user",
        "mariadb_database", "mariadb_password", "mariadb_root_password", "mariadb_conf"), "The edit")


def test_PCPY_16(bench):
    """Save the new environment when moving a database to another project."""
    route = _mariadb(bench)
    project = bench.project()
    bench.step = "Find the target environment"
    target = {"environment_uuid": bench.api("GET", "projects/" + project)["environments"][0]["uuid"]}
    bench.step = "Move the database"
    bench.api("POST", route + "/move", 200, target)
    bench.step = "Move the database to the same environment again"
    bench.api("POST", route + "/move", 400, target)
