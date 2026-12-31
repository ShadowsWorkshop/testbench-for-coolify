import ipaddress
import json
import re
import subprocess

import pytest

from ..bench import CheckFailed, check, docker, name, token, wait
from ..deployment import containers, encoded, queue
from ..running import host, inspect
from .test_config_resources import _apply, _document, _link, _named, _project


def _runner_gateway():
    try:
        value = docker("network", "inspect", "coolify", "--format", "{{(index .IPAM.Config 0).Gateway}}")
        return str(ipaddress.IPv4Address(value))
    except (ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The runner Docker gateway could not be read") from None


def _image_app(**fields):
    return {
        "type": "application", "build": {"pack": "dockerimage"},
        "image": {"name": "nginx", "tag": "1.29.4-alpine"},
        "ports": {"exposes": "80"}, "settings": {"is_auto_deploy_enabled": False},
    } | fields


def _deploy_app(bench, app):
    deployment = queue(bench, app)
    bench.step = "Wait for the transfer fixture application deployment"

    def finished():
        state = bench.api("GET", "deployments/" + deployment)["status"]
        if state in ("queued", "in_progress"):
            return False
        check(state == "finished", "Application deployment did not finish successfully")
        return True

    wait(finished, "the fixture application deployment to finish", 150)
    bench.step = "Find the running application container"

    def container():
        ids = containers(app)
        return inspect(ids[0]) if len(ids) == 1 else None

    return wait(container, "one running application container", 45)


def _server_records(bench):
    bench.step = "Create a metadata-only server on a separate runner SSH endpoint"
    keys = bench.api("GET", "security/keys")
    check(keys, "The runner SSH key fixture is missing")
    server = bench.api("POST", "servers", 201, {
        "name": name(), "ip": "host.docker.internal", "port": 22260,
        "private_key_uuid": keys[0]["uuid"], "instant_validate": False,
    })["uuid"]
    project, environment = _project(bench)
    scope = f"projects/{project}/environments/{environment}"
    scope_routes = ("team/envs", f"servers/{server}/envs", f"projects/{project}/envs", scope + "/envs")
    bench.step = "Create team, server, project and environment variables"
    for route, key in zip(scope_routes, ("PRTR_TEAM", "PRTR_SERVER", "PRTR_PROJECT", "PRTR_ENV")):
        bench.api("POST", route, 201, {"key": key, "value": "fixture"})

    fields = {"project_uuid": project, "environment_uuid": environment,
              "server_uuid": server, "instant_deploy": False}
    bench.step = "Create an application with a domain and a tag on the export server"
    app = bench.api("POST", "applications/dockerimage", 201, fields | {
        "name": name(), "docker_registry_image_name": "nginx",
        "docker_registry_image_tag": "1.29.4-alpine", "ports_exposes": "80",
        "domains": "http://" + name() + ".127.0.0.1.sslip.io",
        "autogenerate_domain": False, "tags": [name()],
    })["uuid"]
    route = "applications/" + app
    bench.step = "Save the application variable, scheduled task, and volume"
    bench.api("POST", route + "/envs", 201, {
        "key": "PRTR_REFERENCE", "value": "{{team.PRTR_TEAM}}", "is_runtime": True,
    })
    bench.api("POST", route + "/scheduled-tasks", 201, {
        "name": "transfer-probe", "command": "true", "frequency": "0 4 * * *",
        "enabled": False, "use_shell": False,
    })
    bench.api("POST", route + "/storages", 201, {
        "type": "persistent", "name": "transfer-data", "mount_path": "/transfer-data",
    })
    bench.step = "Save file mount content on the export application"
    bench.api("POST", route + "/storages", 201, {
        "type": "file", "mount_path": "/transfer-note", "content": "fixture",
    })

    bench.step = "Create a database and save its disabled backup schedule"
    database = bench.api("POST", "databases/postgresql", 201, {
        "project_uuid": project, "environment_uuid": environment,
        "server_uuid": server, "name": name(), "image": "postgres:15.15-alpine",
    })["uuid"]
    bench.api("POST", f"databases/{database}/backups", 201, {
        "frequency": "0 3 * * *", "enabled": False, "backup_now": False, "save_s3": False,
    })
    bench.step = "Create a Compose service with a variable-backed file mount"
    service = bench.api("POST", "services", 201, fields | {
        "name": name(),
        "docker_compose_raw": encoded("""services:
  web:
    image: nginx:1.29.4-alpine
    volumes:
      - "${PRTR_PATH:-./fixture}:/transfer-bind"
"""),
    })["uuid"]
    return server, project, environment, app, database, service


def _inspect_export(ids):
    check(all(re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in ids), "Invalid transfer fixture identifier")
    server, project, environment, app, database, service = ids
    # Inspect the bundle entirely inside PHP. Only a fixed-width string of booleans leaves the container.
    script = r"""
$server = App\Models\Server::whereUuid('%s')->firstOrFail();
$service = App\Models\Service::whereUuid('%s')->firstOrFail();
$file = $service->applications()->where('name', 'web')->firstOrFail()
    ->fileStorages()->where('mount_path', '/transfer-bind')->firstOrFail();
// Seed the pending alternate bind path that the storage editor lets the user apply.
$file->forceFill(['variable_fs_path' => dirname($file->fs_path).'/alternate'])->saveQuietly();
$bundle = app(App\Services\ServerTransfer\ServerTransferExporter::class)->export($server);
$project = collect($bundle['projects'])->firstWhere('uuid', '%s') ?? [];
$environment = collect($project['environments'] ?? [])->firstWhere('uuid', '%s') ?? [];
$app = collect($environment['applications'] ?? [])->firstWhere('uuid', '%s') ?? [];
$db = collect($environment['databases'] ?? [])->firstWhere('uuid', '%s') ?? [];
$service = collect($environment['services'] ?? [])->firstWhere('uuid', '%s') ?? [];
$part = collect($service['applications'] ?? [])->firstWhere('name', 'web') ?? [];
$mount = collect($part['file_storages'] ?? [])->firstWhere('mount_path', '/transfer-bind') ?? [];
echo 'TRANSFER_RESULT:'.implode('', array_map(fn ($ok) => $ok ? '1' : '0', [
    $app !== [] && $db !== [] && $service !== [],
    collect(data_get($bundle, 'shared_environment_variables.team', []))->contains('key', 'PRTR_TEAM'),
    collect(data_get($bundle, 'shared_environment_variables.server', []))->contains('key', 'PRTR_SERVER'),
    collect($project['shared_environment_variables'] ?? [])->contains('key', 'PRTR_PROJECT'),
    collect($environment['shared_environment_variables'] ?? [])->contains('key', 'PRTR_ENV'),
    collect($app['environment_variables'] ?? [])->contains('key', 'PRTR_REFERENCE'),
    filled(data_get($app, 'attributes.fqdn')) && count($app['tags'] ?? []) === 1,
    count($app['scheduled_tasks'] ?? []) === 1 && count($db['scheduled_backups'] ?? []) === 1,
    count($app['persistent_storages'] ?? []) === 1 && $mount !== [],
    data_get(collect($app['file_storages'] ?? [])->firstWhere('mount_path', '/transfer-note'), 'content') === 'fixture',
    ($mount['variable_fs_path'] ?? null) === $file->variable_fs_path,
])).PHP_EOL;
""" % (server, service, project, environment, app, database, service)
    try:
        output = docker("exec", "coolify", "php", "artisan", "tinker", "--execute", script)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The PHP transfer exporter did not complete") from None
    verdicts = re.search(r"^TRANSFER_RESULT:([01]{11})$", output, re.M)
    check(verdicts, "The PHP transfer exporter did not return presence checks")
    return verdicts[1]


def test_PRTR_01(bench):
    """Export all resource groups and keep a Compose mount's pending variable path."""
    if not bench.php:
        pytest.skip("The release has no standalone API or Go CLI for the server exporter")
    ids = _server_records(bench)
    bench.step = "Inspect the transfer bundle without returning its contents"
    result = _inspect_export(ids)
    messages = (
        "Server export omitted an application, database, or service",
        "Server export omitted a referenced team variable",
        "Server export omitted the server variable",
        "Server export omitted the project variable",
        "Server export omitted the environment variable",
        "Application export omitted the scoped variable reference",
        "Application export omitted the domain or tag",
        "Resource export omitted the task or backup schedule",
        "Resource export omitted the volume or file mount",
        "Application export did not preserve file mount content",
        "Service file storage export omitted variable_fs_path",
    )
    for ok, message in zip(result, messages):
        check(ok == "1", message)


def test_PRTR_02(bench):
    """Refuse a source Coolify version that the importer cannot read."""
    params = {"server_uuid": name(), "ip": _runner_gateway(), "port": 22, "schema_version": 1}
    bench.step = "Check that the runner SSH endpoint is accepted for a supported bundle"
    valid = bench.http.get("servers/import/check", params=params)
    check(valid.status_code == 200, "Server import preflight refused the runner SSH control")
    bench.step = "Check a source version newer than the installed importer"
    invalid = bench.http.get("servers/import/check", params=params | {"coolify_version": "99999.0.0"})
    check(invalid.status_code == 422, "Server import preflight accepted an unsupported coolify_version")


def test_PRTR_03(bench):
    """Refuse moving a managed application onto an existing config key without changing ownership."""
    host(bench)
    key, source_name, target_name = name(), name(), name()
    source_project, source_env = _project(bench)
    target_project, target_env = _project(bench)
    source_link = _link(bench, source_project)
    target_link = _link(bench, target_project)
    _apply(bench, source_link, _document({key: _image_app(name=source_name)}))
    _apply(bench, target_link, _document({key: _image_app(name=target_name)}))
    route = _named(bench, "applications", source_name)
    other = _named(bench, "applications", target_name)
    bench.step = "Move the source application into the environment with the occupied config key"
    response = bench.http.post(route + "/move", json={"environment_uuid": target_env})
    bench.step = "Check the ownership of both records after the move attempt"
    original = bench.api("GET", f"projects/{source_project}/{source_env}")["applications"]
    target = bench.api("GET", f"projects/{target_project}/{target_env}")["applications"]
    check(any(route.endswith("/" + record["uuid"]) for record in original),
          "Application move lost the source record on a config_key conflict")
    check(any(other.endswith("/" + record["uuid"]) for record in target),
          "Application move lost the destination record on a config_key conflict")
    check(response.status_code in (409, 422), "Application move did not report a config_key conflict")


def test_PRTR_04(bench):
    """Prevent a move from silently dropping a required environment variable at redeploy."""
    server = host(bench)
    bearer = token("root")
    project, source = _project(bench)
    target_project, target = _project(bench)
    target_scope = f"projects/{target_project}/environments/{target}/envs"
    source_scope = f"projects/{project}/environments/{source}/envs"
    bench.step = "Create the shared variable only in the source environment"
    bench.api("POST", source_scope, 201, {"key": "PRTR_REQUIRED", "value": "fixture"}, bearer=bearer)
    check(not any(row.get("key") == "PRTR_REQUIRED" for row in bench.api("GET", target_scope, bearer=bearer)),
          "The destination already has the required environment variable")
    bench.step = "Set up an application that uses the source environment variable"
    app = bench.api("POST", "applications/dockerimage", 201, {
        "project_uuid": project, "environment_uuid": source, "server_uuid": server,
        "name": name(), "docker_registry_image_name": "nginx", "docker_registry_image_tag": "1.29.4-alpine",
        "ports_exposes": "80", "autogenerate_domain": False,
    })["uuid"]
    route = "applications/" + app
    bench.api("POST", route + "/envs", 201, {
        "key": "PRTR_RESOLVED", "value": "{{environment.PRTR_REQUIRED}}", "is_runtime": True,
    }, bearer=bearer)
    initial = _deploy_app(bench, app)
    bench.step = "Verify the shared dependency in the source application"
    check("PRTR_RESOLVED=fixture" in initial["Config"]["Env"], "The source application did not resolve its environment variable")
    bench.step = "Move the application to an environment without its dependency"
    response = bench.http.post(route + "/move", json={"environment_uuid": target})
    check(response.status_code in (200, 409, 422), "Application move returned an unexpected status for a missing dependency")
    if response.status_code != 200:
        return
    updated = _deploy_app(bench, app)
    bench.step = "Verify the runtime dependency after moving and redeploying"
    check("PRTR_RESOLVED=fixture" in updated["Config"]["Env"],
          "Application move silently lost the environment variable dependency")
