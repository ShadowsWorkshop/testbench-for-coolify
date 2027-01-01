"""Compare saved values and configuration hashes with the running containers."""

import os
from time import monotonic

from ..bench import CheckFailed, check, wait
from ..deployment import containers, queue
from ..running import host, inspect
from .test_applications import _app
from .test_builds import docker_checked
from .test_running_variables import environment, expect, ref, resource_location, save, shared
from .test_services import service

REDIS = "redis:7.4.7-alpine"
NGINX = "nginx:1.29.4-alpine"
MIB = 1024 ** 2


def _running(container, old=None):
    row = inspect(container)
    if row and row["State"]["Running"] and row["Id"] != old:
        return row
    return None


def _recorded_hash(bench, route):
    bench.step = "Read the recorded configuration of the running resource"

    def recorded():
        row = bench.api("GET", route)
        if row.get("status", "").startswith("running"):
            return row.get("config_hash")
        return None

    return wait(recorded, "a configuration hash for the running resource", 35)


def _expect_changed_hash(bench, route, before, message):
    bench.step = "Check that the restart records the new configuration"
    try:
        wait(lambda: (current := bench.api("GET", route).get("config_hash")) and current != before,
             "a different configuration hash", 15)
    except CheckFailed:
        raise CheckFailed(message) from None


def _restart_database(bench, route, container, old):
    bench.step = "Restart the database with the saved settings"
    response = bench.http.post(route + "/restart", json={})
    check(response.status_code in (200, 409), "The database restart was refused")
    retry_at = monotonic() + 22
    retried = False

    def replacement():
        nonlocal retried
        row = inspect(container)
        if row and row["State"]["Running"]:
            if row["Id"] != old:
                return row
            if not retried and monotonic() >= retry_at:
                # The earlier request can be dropped while the previous start settles (#13176).
                response = bench.http.post(route + "/restart", json={})
                check(response.status_code in (200, 409), "The database restart retry was refused")
                retried = True
        return None

    return wait(replacement, "a replacement Redis container", 75)


def _php_database_checker(uuid, *, initialize=False):
    # PHP initializes the hash when the configuration page is opened.
    check(uuid.replace("-", "").isalnum(), "The Redis fixture has an unexpected identifier")
    save_hash = "true" if initialize else "false"
    script = (f"$db = App\\Models\\StandaloneRedis::whereUuid('{uuid}')->firstOrFail(); "
              f"echo $db->isConfigurationChanged({save_hash}) ? 'changed' : 'same';")
    result = docker_checked("Could not read the PHP database configuration checker",
                            "exec", "coolify", "php", "artisan", "tinker", "--execute", script)
    check(result in ("changed", "same"), "The PHP configuration checker did not return a result")
    return result


def test_PRPF_73(bench):
    """Resolve the same shared reference the same way in either position."""
    # Go: backend/internal/envvars/values.go:96-97,126-130 scans once, then replaces in the entire value.
    # PHP: app/Models/EnvironmentVariable.php:1056-1058,1090-1092 does the same.
    host(bench)
    route = _app(bench, docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine",
                 ports_exposes="80")
    app = route.split("/")[1]
    suffix = app.upper().replace("-", "_")
    key = "PRPF_CHAIN_BASE_" + suffix
    alias = "PRPF_CHAIN_ALIAS_" + suffix
    base_ref, alias_ref = ref("team", key), ref("team", alias)
    shared(bench, "team", key, "resolved")
    shared(bench, "team", alias, base_ref)
    save(bench, route, "PRPF_ALIAS_FIRST", alias_ref + "|" + base_ref, is_literal=True)
    save(bench, route, "PRPF_ALIAS_LAST", base_ref + "|" + alias_ref, is_literal=True)
    deployment = queue(bench, app)
    bench.step = "Deploy the application with both reference orders"

    def finished():
        state = bench.api("GET", "deployments/" + deployment)["status"]
        check(state in ("queued", "pending", "in_progress", "finished"), "The fixture deployment failed")
        return state == "finished"

    wait(finished, "the finished fixture deployment", 80)

    def deployed():
        ids = containers(app)
        return _running(ids[0]) if len(ids) == 1 else None

    row = wait(deployed, "the running fixture application", 20)
    bench.step = "Compare the alias expansion in both positions"
    actual = environment(row)
    first = actual.get("PRPF_ALIAS_FIRST", "").split("|")
    last = actual.get("PRPF_ALIAS_LAST", "").split("|")
    check(len(first) == len(last) == 2 and first[1] == last[0] == "resolved",
          "The direct shared references did not resolve in both values")
    check(first[0] == last[1],
          "The same shared alias resolves in one position and stays a reference in the other")


def test_PRPF_74(bench):
    """Detect a changed database memory limit in the hash that drives the restart hint."""
    # Go: backend/internal/dbstart/start.go:206 applies the limit, but servicefiles/database.go:12-53 omits it.
    # PHP: app/Models/StandaloneRedis.php:157-163 hashes the image, ports, configuration, health and variables.
    _, _, fields = resource_location(bench)
    bench.step = "Create Redis with a 128 MiB memory limit"
    uuid = bench.api("POST", "databases/redis", 201, fields | {"image": REDIS, "limits_memory": "128m"})["uuid"]
    route = "databases/" + uuid
    bench.api("POST", route + "/start", 200, {})
    old = wait(lambda: _running(uuid), "the first Redis container", 80)
    check(old["HostConfig"]["Memory"] == 128 * MIB, "Docker did not apply the first memory limit")
    php = os.environ.get("CLUSTER") == "php"
    if php:
        _php_database_checker(uuid, initialize=True)
    before = _recorded_hash(bench, route)
    bench.step = "Save a 192 MiB limit and check that Docker still uses 128 MiB"
    bench.api("PATCH", route, 200, {"limits_memory": "192m"})
    check(bench.api("GET", route).get("limits_memory") == "192m", "The API did not keep the new memory limit")
    current = inspect(uuid)
    check(current and current["Id"] == old["Id"] and current["HostConfig"]["Memory"] == 128 * MIB,
          "The saved memory limit took effect before restart or the original container stopped")
    pending = _php_database_checker(uuid) if php else None
    new = _restart_database(bench, route, uuid, old["Id"])
    check(new["HostConfig"]["Memory"] == 192 * MIB, "Docker did not apply the saved limit after restart")
    if php:
        bench.step = "Check that the PHP configuration checker detected the pending limit"
        check(pending == "changed", "Docker applied the new limit after restart, but the checker reported no pending change")
        return
    _expect_changed_hash(bench, route, before,
                         "Docker changed from 128 MiB to 192 MiB, but the configuration hash stayed the same")


def test_PRPF_75(bench):
    """Detect a changed shared value used by a running service in its configuration hash."""
    # Go: backend/internal/servicefiles/servicefiles.go:127-154 resolves the value;
    # backend/internal/servicefiles/hash.go:121-131 hashes the stored reference.
    # PHP: app/Models/Service.php:189-198 hashes stored variable values.
    host(bench)
    project = bench.project()
    endpoint = shared(bench, "projects/" + project, "PRPF_SHARED", "first")
    route, _ = service(bench, f"""services:
  web:
    image: {NGINX}
    environment:
      PRPF_EFFECTIVE: "${{PRPF_SETTING}}"
""", project=project)
    bench.step = "Save the service variable as a reference to the shared value"
    rows = bench.api("GET", route + "/envs")
    method = "PATCH" if any(row["key"] == "PRPF_SETTING" for row in rows) else "POST"
    save(bench, route, "PRPF_SETTING", ref("project", "PRPF_SHARED"), method=method)
    bench.api("POST", route + "/start", 200, {})
    container = "web-" + route.split("/")[1]
    old = wait(lambda: _running(container), "the first service container", 75)
    expect(bench, old, {"PRPF_EFFECTIVE": "first"})
    before = _recorded_hash(bench, route)

    bench.step = "Edit only the shared value and inspect the original service container"
    bench.api("PATCH", endpoint, 200, {"value": "second"})
    current = inspect(container)
    check(current and current["Id"] == old["Id"], "The shared value edit replaced the container")
    expect(bench, current, {"PRPF_EFFECTIVE": "first"})

    bench.step = "Restart the service to apply the shared value"
    bench.api("POST", route + "/restart", 200, {})
    new = wait(lambda: _running(container, old["Id"]), "the replacement service container", 75)
    expect(bench, new, {"PRPF_EFFECTIVE": "second"})
    _expect_changed_hash(bench, route, before,
                         "Docker got the updated shared value, but the configuration hash stayed the same")
