import base64
import secrets
import subprocess

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import containers, create, queue, response_at, verify
from ..running import IMAGE, database, host, inspect, running, serves, service
from ..workloads import healthy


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


def _mv_uuid(route):
    return route.split("/")[1]


def _mv_clone(bench, route):
    server = host(bench)
    bench.step = "Resolve the source Docker destination"
    destination = bench.api("GET", f"servers/{server}/destinations")[0]["uuid"]
    label = name()
    bench.step = "Request a clone with persistent volume data"
    result = bench.api("POST", route + "/clone", 201,
                       {"destination_uuid": destination, "clone_volumes": True, "name": label})
    clone = route.split("/")[0] + "/" + result["uuid"]
    check(clone != route, "The clone API returned the source resource")
    bench.step = "Read the requested name on the copy"
    check(bench.api("GET", clone).get("name") == label, "The clone did not keep its requested name")
    return clone


def _mv_running_status(bench, route):
    bench.step = "Wait for the source to report that it is running"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running resource status", 90)


def _mv_app_container(route):
    ids = containers(_mv_uuid(route))
    if len(ids) == 1:
        return inspect(ids[0])
    return None


def _mv_deploy(bench, route):
    deployment = queue(bench, _mv_uuid(route))
    bench.step = "Wait for application deployment to finish"

    def finished():
        state = bench.api("GET", "deployments/" + deployment)["status"]
        if state in ("queued", "in_progress"):
            return False
        check(state == "finished", "The application deployment did not finish successfully")
        return True

    wait(finished, "a finished application deployment", 150)
    bench.step = "Find the running application container"
    return wait(lambda: _mv_app_container(route), "one running application container", 60)


def _mv_create_app(bench):
    host(bench)
    _, app, _, marker = create(bench)
    return "applications/" + app, marker


def _mv_resumed(bench, original, lookup):
    bench.step = "Wait for the source container to resume after copying"

    def restarted():
        row = lookup()
        if row and row["State"]["Running"] and row["State"]["StartedAt"] != original["State"]["StartedAt"]:
            return row
        return None

    return wait(restarted, "the source container to resume after cloning", 150)


def _mv_command(*args):
    try:
        return docker(*args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The Docker fixture command failed") from None


def _mv_put_file(container, marker):
    _mv_command("exec", container["Id"], "sh", "-ec",
                'printf "%s" "$1" > /probe/marker', "write-marker", marker)


def _mv_get_file(container):
    return _mv_command("exec", container["Id"], "cat", "/probe/marker")


def _mv_volume_at(container, path):
    return next((row["Name"] for row in container["Mounts"]
                 if row["Type"] == "volume" and row["Destination"] == path), None)


def _mv_separate_volumes(source, copy, path):
    original_name = _mv_volume_at(source, path)
    copy_name = _mv_volume_at(copy, path)
    check(original_name and copy_name, "A container did not mount its persistent volume")
    check(original_name != copy_name, "The source and copy mounted the same Docker volume")


def _mv_compare_files(bench, source, copy, marker):
    bench.step = "Compare the copied data and the two volume mounts"
    _mv_separate_volumes(source, copy, "/probe")
    check(_mv_get_file(copy) == marker, "The clone did not receive the source volume marker")
    bench.step = "Change the copy and check that the source data is independent"
    replacement = name()
    _mv_put_file(copy, replacement)
    check(_mv_get_file(copy) == replacement, "The copy did not retain its updated marker")
    check(_mv_get_file(source) == marker, "Writing to the copy changed the source volume")
    return replacement


def _mv_db_command(engine, container, statement):
    commands = {
        "postgresql": 'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" '
                      '-d "$POSTGRES_DB" -XAtq -v ON_ERROR_STOP=1 -c "$1"',
        "mysql": 'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -h 127.0.0.1 -u root '
                 '-NB "$MYSQL_DATABASE" -e "$1"',
        "mariadb": 'MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb -h 127.0.0.1 -u root '
                   '-NB "$MARIADB_DATABASE" -e "$1"',
        "mongodb": 'mongosh --quiet --host 127.0.0.1 --authenticationDatabase admin '
                   '-u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --eval "$1"',
        "redis": 'REDISCLI_AUTH="$REDIS_PASSWORD" redis-cli --raw -e "$@"',
    }
    words = statement if isinstance(statement, tuple) else (statement,)
    return _mv_command("exec", container, "sh", "-ec", commands[engine], "probe-query", *words)


def _mv_db_ready(bench, route, engine):
    bench.step = "Wait for the database to accept queries"
    container = _mv_uuid(route)
    healthy(container)
    query = {"redis": ("PING",), "mongodb": 'print("1")'}.get(engine, "SELECT 1")
    expected = "PONG" if engine == "redis" else "1"

    def accepts_queries():
        try:
            return _mv_db_command(engine, container, query) == expected
        except CheckFailed:
            return False

    wait(accepts_queries, "a successful database client query", 45)
    return container


def _mv_clone_database(bench, engine, image, mount):
    route, _ = database(bench, engine, image)
    original = _mv_db_ready(bench, route, engine)
    _mv_running_status(bench, route)
    marker, changed = name(), name()
    if engine == "redis":
        insert, read, update = ("SET", "probe", marker), ("GET", "probe"), ("SET", "probe", changed)
    elif engine == "mongodb":
        prefix = 'const rows = db.getSiblingDB("clone_probe").markers; '
        insert = prefix + f'rows.insertOne({{_id: 1, marker: "{marker}"}})'
        read = prefix + 'print(rows.findOne({_id: 1})?.marker ?? "")'
        update = prefix + f'rows.updateOne({{_id: 1}}, {{$set: {{marker: "{changed}"}}}})'
    else:
        bench.step = "Create a table in the source database"
        _mv_db_command(engine, original, "CREATE TABLE clone_probe (marker VARCHAR(100) NOT NULL)")
        insert = f"INSERT INTO clone_probe VALUES ('{marker}')"
        read = "SELECT marker FROM clone_probe"
        update = f"UPDATE clone_probe SET marker = '{changed}'"

    bench.step = "Write a marker through the source database client"
    _mv_db_command(engine, original, insert)
    if engine == "redis":
        check(_mv_db_command(engine, original, ("SAVE",)) == "OK", "Redis could not persist the source marker")
    check(_mv_db_command(engine, original, read) == marker, "The source database did not store the marker")
    initial = inspect(original)
    check(initial, "The source database container vanished before the clone")
    copy = _mv_clone(bench, route)
    source = _mv_resumed(bench, initial, lambda: inspect(original))
    _mv_db_ready(bench, route, engine)
    bench.step = "Start the copied database after the source has resumed"
    bench.api("POST", copy + "/start", 200, {})
    copied = _mv_db_ready(bench, copy, engine)
    container = inspect(copied)
    check(container, "The copied database container vanished")
    bench.step = "Compare the copied volume and its database contents"
    _mv_separate_volumes(source, container, mount)
    check(_mv_db_command(engine, copied, read) == marker, "The copied database did not receive the source data")
    bench.step = "Change only the copied database"
    _mv_db_command(engine, copied, update)
    check(_mv_db_command(engine, copied, read) == changed, "The copied database did not store its update")
    check(_mv_db_command(engine, original, read) == marker, "An update to the copy changed the source database")


def _mv_move(bench, route):
    target = bench.project()
    bench.step = "Find the destination environment in the new project"
    environment = bench.api("GET", f"projects/{target}/environments")[0]["uuid"]
    bench.step = "Move the live resource through the API"
    moved = bench.api("POST", route + "/move", 200, {"environment_uuid": environment})
    check(moved.get("environment_uuid") == environment, "The move did not return the destination environment")


def test_PRMV_01(bench):
    """Clone a running application volume and keep the copy after deleting the source."""
    route, marker = _mv_create_app(bench)
    _storage(bench, route, "/probe")
    initial = _mv_deploy(bench, route)
    bench.step = "Write the initial application volume marker"
    _mv_put_file(initial, marker)
    _mv_running_status(bench, route)
    copy = _mv_clone(bench, route)
    source = _mv_resumed(bench, initial, lambda: _mv_app_container(route))
    copied = _mv_deploy(bench, copy)
    replacement = _mv_compare_files(bench, source, copied, marker)
    bench.step = "Delete the source application and its storage"
    bench.api("DELETE", route + "?delete_volumes=true")
    wait(lambda: inspect(source["Id"]) is None, "removal of the source application container", 60)
    old_volume = _mv_volume_at(source, "/probe")
    bench.step = "Wait for Docker to remove the source volume"
    wait(lambda: old_volume not in _mv_command("volume", "ls", "-q").splitlines(),
         "removal of the source Docker volume", 60)
    bench.step = "Read the copy after deletion of the source volume"
    check(_mv_get_file(copied) == replacement, "Deleting the source removed the data of the copy")


def test_PRMV_02(bench):
    """Clone PostgreSQL data with an independent data volume."""
    _mv_clone_database(bench, "postgresql", "postgres:15.15-alpine", "/var/lib/postgresql/data")


def test_PRMV_03(bench):
    """Clone the Redis snapshot with an independent data volume."""
    _mv_clone_database(bench, "redis", "redis:7.4.7-alpine", "/data")


def test_PRMV_04(bench):
    """Clone MariaDB rows with an independent data volume."""
    _mv_clone_database(bench, "mariadb", "mariadb:11.4.8", "/var/lib/mysql")


def test_PRMV_05(bench):
    """Clone MySQL rows with an independent data volume."""
    _mv_clone_database(bench, "mysql", "mysql:8.4.7", "/var/lib/mysql")


def test_PRMV_06(bench):
    """Clone MongoDB documents with an independent data volume."""
    _mv_clone_database(bench, "mongodb", "mongo:7.0.28", "/data/db")


def test_PRMV_07(bench):
    """Clone a running service volume and move the copy without replacing its container."""
    marker = name()
    route, [initial] = service(bench, f"""services:
  web:
    image: {IMAGE}
    environment:
      TEST_MARKER: {marker}
    volumes:
      - state:/probe
volumes:
  state: {{}}
""", "web")
    bench.step = "Write the source service's volume data"
    _mv_put_file(initial, marker)
    _mv_running_status(bench, route)
    copy = _mv_clone(bench, route)
    source = _mv_resumed(bench, initial, lambda: inspect("web-" + _mv_uuid(route)))
    bench.step = "Start the copied service"
    bench.api("POST", copy + "/start", 200, {})
    copied = running(bench, "web-" + _mv_uuid(copy))
    replacement = _mv_compare_files(bench, source, copied, marker)
    _mv_move(bench, copy)
    bench.step = "Verify the moved service is still running with its data"
    row = inspect(copied["Id"])
    check(row and row["State"]["Running"] and row["State"]["StartedAt"] == copied["State"]["StartedAt"],
          "Moving the service restarted or removed its container")
    check(_mv_get_file(row) == replacement, "Moving the service lost the copied volume data")


def _mv_wait_for_stopped_copy_data(bench, route, marker):
    bench.step = "Read the persistent storage assigned to the stopped copy"
    rows = bench.api("GET", route + "/storages")["persistent_storages"]
    matches = [row["name"] for row in rows if row["mount_path"] == "/probe"]
    check(len(matches) == 1, "The stopped copy does not have exactly one marker volume")
    volume = matches[0]
    bench.step = "Wait for the clone job to write the marker without starting the resource"

    def has_marker():
        if volume not in _mv_command("volume", "ls", "-q").splitlines():
            return False
        try:
            return docker("run", "--rm", "--mount", f"type=volume,source={volume},target=/copy,readonly",
                          "--entrypoint", "cat", IMAGE, "/copy/marker") == marker
        except subprocess.CalledProcessError:
            return False

    wait(has_marker, "the copied marker on the stopped resource volume", 120)
    return volume


def test_PRMV_08(bench):
    """Clone a stopped application twice without starting either source."""
    route, marker = _mv_create_app(bench)
    _storage(bench, route, "/probe")
    container = _mv_deploy(bench, route)
    bench.step = "Write the marker and stop the source application"
    _mv_put_file(container, marker)
    _mv_running_status(bench, route)
    bench.step = "Stop the source before requesting a copy"
    bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
    wait(lambda: bench.api("GET", route)["status"].startswith("exited") and not _mv_app_container(route),
         "the source application to stop", 90)
    first = _mv_clone(bench, route)
    first_volume = _mv_wait_for_stopped_copy_data(bench, first, marker)
    second = _mv_clone(bench, first)
    second_volume = _mv_wait_for_stopped_copy_data(bench, second, marker)
    bench.step = "Check that the two sources stayed stopped and all volumes are distinct"
    check(not containers(_mv_uuid(route)) and not containers(_mv_uuid(first)),
          "Cloning a stopped resource started one of the source applications")
    check(len({_mv_volume_at(container, "/probe"), first_volume, second_volume}) == 3,
          "The clone chain reused one of its parent volumes")
    final = _mv_deploy(bench, second)
    bench.step = "Read the marker after deploying the second clone"
    check(_mv_get_file(final) == marker, "The second clone did not start with the original volume data")


def test_PRMV_09(bench):
    """Keep live logs and volume data when moving an application and deploying it again."""
    route, marker = _mv_create_app(bench)
    _storage(bench, route, "/probe")
    container = _mv_deploy(bench, route)
    bench.step = "Write the volume marker and generate a distinct HTTP log entry"
    _mv_put_file(container, marker)
    endpoint = verify(bench, _mv_uuid(route), marker)
    log_marker = name()
    reply = response_at(endpoint + log_marker)
    check(reply is not None and reply.status_code == 404, "The fixture request did not reach the application")
    bench.step = "Find the log entry before moving"
    wait(lambda: log_marker in str(bench.api("GET", route + "/logs?lines=50").get("logs", "")),
         "the fixture request in the application log", 30)
    _mv_move(bench, route)
    bench.step = "Read the same log history immediately after the move"
    check(log_marker in str(bench.api("GET", route + "/logs?lines=50").get("logs", "")),
          "Moving the application lost access to its existing logs")
    updated = _mv_deploy(bench, route)
    bench.step = "Check the existing volume after redeploying in the new project"
    check(_mv_volume_at(updated, "/probe") == _mv_volume_at(container, "/probe"),
          "Redeployment after the move used another Docker volume")
    check(_mv_get_file(updated) == marker, "Redeployment after the move lost the volume data")


def _mv_backup_executions(bench, route):
    rows = bench.api("GET", route + "/executions")
    return (rows.get("executions") if isinstance(rows, dict) else rows) or []


def test_PRMV_10(bench):
    """Keep successful backup history when moving a running PostgreSQL database."""
    route, _ = database(bench, "postgresql", "postgres:15.15-alpine")
    uuid = _mv_db_ready(bench, route, "postgresql")
    _mv_running_status(bench, route)
    bench.step = "Create a disabled backup schedule and take one local backup"
    schedule = bench.api("POST", route + "/backups", 201, {
        "frequency": "0 0 * * *", "enabled": False, "backup_now": True, "save_s3": False,
    })
    backup = f"{route}/backups/{schedule['uuid']}"
    bench.step = "Wait for the backup to succeed in the source project"
    original = wait(lambda: next((row for row in _mv_backup_executions(bench, backup)
                                  if row["status"] == "success"), None),
                    "a successful backup execution before the move", 90)
    initial = inspect(uuid)
    check(initial, "The database container disappeared before the move")
    _mv_move(bench, route)
    bench.step = "Check container identity and backup history after moving"
    current = inspect(uuid)
    check(current and current["State"]["Running"] and current["Id"] == initial["Id"]
          and current["State"]["StartedAt"] == initial["State"]["StartedAt"],
          "Moving the database replaced or stopped its container")
    check(any(row["uuid"] == original["uuid"] and row["status"] == "success"
              for row in _mv_backup_executions(bench, backup)),
          "The database move lost its successful backup execution")


def test_PRMV_11(bench):
    """Clone a mounted configuration file without sharing its backing file."""
    route, marker = _mv_create_app(bench)
    bench.step = "Save a file mount with fixture content"
    bench.api("POST", route + "/storages", 201, {"type": "file", "mount_path": "/probe.txt", "content": marker})
    initial = _mv_deploy(bench, route)
    bench.step = "Verify the source mounted the configuration file"
    check(_mv_command("exec", initial["Id"], "cat", "/probe.txt") == marker,
          "The source configuration file did not contain its saved content")
    copy = _mv_clone(bench, route)
    current = _mv_deploy(bench, copy)
    bench.step = "Check the copied content and the independent bind source"
    check(_mv_command("exec", current["Id"], "cat", "/probe.txt") == marker,
          "The copied configuration file lost its saved content")

    source_paths = [mount["Source"] for mount in initial["Mounts"] if mount["Destination"] == "/probe.txt"]
    copy_paths = [mount["Source"] for mount in current["Mounts"] if mount["Destination"] == "/probe.txt"]
    check(source_paths and copy_paths and source_paths != copy_paths,
          "The source and clone share the same configuration file path")


def test_PRMV_12(bench):
    """Keep the source port available when starting a same-host application clone."""
    route, marker = _mv_create_app(bench)
    bench.step = "Publish the source application on a fixed host port"
    bench.api("PATCH", route, 200, {"ports_mappings": "18940:8080"})
    _mv_deploy(bench, route)
    serves(bench, 18940, marker)
    copy = _mv_clone(bench, route)
    bench.step = "Check that the copy does not claim the source's published port"
    mappings = bench.api("GET", copy).get("ports_mappings") or ""
    check("18940:8080" not in mappings, "The copy kept the source application's occupied host port")
    _mv_deploy(bench, copy)
    serves(bench, 18940, marker)
