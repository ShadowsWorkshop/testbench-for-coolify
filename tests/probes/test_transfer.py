import json
import re
import subprocess

import pytest

from ..bench import CheckFailed, check, docker, name
from ..deployment import encoded
from ..running import host
from .test_config_resources import _apply, _document, _link, _named, _project


def _image_app(**fields):
    return {
        "type": "application", "build": {"pack": "dockerimage"},
        "image": {"name": "nginx", "tag": "1.29.4-alpine"},
        "ports": {"exposes": "80"}, "settings": {"is_auto_deploy_enabled": False},
    } | fields


def _plan_document(bench, environment, document):
    bench.step = "Plan the unchanged Project Config document"
    response = bench.http.post(f"environments/{environment}/config/plan", json={"file": json.dumps(document)})
    check(response.status_code in (200, 422), "Project Config plan returned an unexpected status")
    return response.json()


def _move(bench, route, environment, *, conflict=False):
    response = bench.http.post(route + "/move", json={"environment_uuid": environment})
    allowed = (200, 403, 409, 422) if conflict else (200, 403)
    check(response.status_code in allowed,
          f"Application move returned unexpected HTTP {response.status_code}")
    if response.status_code == 403:
        try:
            reason = response.json().get("message", "")
        except (ValueError, AttributeError):
            reason = ""
        check(isinstance(reason, str) and reason.startswith("Managed by coolify.json"),
              "Application move returned HTTP 403 without the Project Config refusal")
    return response.status_code == 200


def _server_records(bench):
    server = host(bench)
    bench.step = "Create a metadata-only export destination"
    keys = bench.api("GET", "security/keys")
    check(keys, "The runner SSH key fixture is missing")
    export_server = bench.api("POST", "servers", 201, {
        "name": name(), "ip": "host.docker.internal", "port": 22260,
        "private_key_uuid": keys[0]["uuid"], "instant_validate": False,
    })["uuid"]
    project, environment = _project(bench)
    scope = f"projects/{project}/environments/{environment}"
    scope_routes = ("team/envs", f"servers/{export_server}/envs", f"projects/{project}/envs", scope + "/envs")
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
    return export_server, project, environment, app, database, service


def _inspect_export(ids):
    check(all(re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in ids), "Invalid transfer fixture identifier")
    export_server, project, environment, app, database, service = ids
    # Inspect the bundle entirely inside PHP. Only a fixed-width string of booleans leaves the container.
    # The exporter refuses localhost. Attach only the fixture rows to the export server inside a rolled-back transaction.
    script = r"""
DB::beginTransaction();
try {
$server = App\Models\Server::whereUuid('%s')->firstOrFail();
$destination = $server->standaloneDockers()->firstOrFail();
$placement = ['destination_id' => $destination->id, 'destination_type' => $destination->getMorphClass()];
App\Models\Application::whereUuid('%s')->update($placement);
App\Models\StandalonePostgresql::whereUuid('%s')->update($placement);
App\Models\Service::whereUuid('%s')->update($placement + ['server_id' => $server->id]);
$service = App\Models\Service::whereUuid('%s')->firstOrFail();
$rawCompose = $service->docker_compose_raw;
$file = $service->applications()->where('name', 'web')->firstOrFail()
    ->fileStorages()->where('mount_path', '/transfer-bind')->firstOrFail();
$bundle = app(App\Services\ServerTransfer\ServerTransferExporter::class)->export($server);
$project = collect($bundle['projects'])->firstWhere('uuid', '%s') ?? [];
$environment = collect($project['environments'] ?? [])->firstWhere('uuid', '%s') ?? [];
$app = collect($environment['applications'] ?? [])->firstWhere('uuid', '%s') ?? [];
$db = collect($environment['databases'] ?? [])->firstWhere('uuid', '%s') ?? [];
$service = collect($environment['services'] ?? [])->firstWhere('uuid', '%s') ?? [];
$part = collect($service['applications'] ?? [])->firstWhere('name', 'web') ?? [];
$mount = collect($part['file_storages'] ?? [])->firstWhere('mount_path', '/transfer-bind') ?? [];
$result = implode('', array_map(fn ($ok) => $ok ? '1' : '0', [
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
    ($mount['fs_path'] ?? null) === $file->fs_path && data_get($service, 'attributes.docker_compose_raw') === $rawCompose,
]));
} finally {
    DB::rollBack();
}
echo 'TRANSFER_RESULT:'.$result.PHP_EOL;
""" % (export_server, app, database, service, service, project, environment, app, database, service)
    try:
        output = docker("exec", "coolify", "php", "artisan", "tinker", "--execute", script)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The PHP transfer exporter did not complete") from None
    verdicts = re.search(r"^TRANSFER_RESULT:([01]{11})$", output, re.M)
    check(verdicts, "The PHP transfer exporter did not return presence checks")
    return verdicts[1]


def test_PRTR_01(bench):
    """Export all resource groups and preserve a Compose mount's saved path and definition."""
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
        "Service export changed the saved bind path or Compose definition",
    )
    for ok, message in zip(result, messages):
        check(ok == "1", message)


def test_PRTR_03(bench):
    """Keep the target plan unchanged after a move onto an occupied config key."""
    host(bench)
    key, source_name, target_name = name(), name(), name()
    source_project, source_env = _project(bench)
    target_project, target_env = _project(bench)
    source_link = _link(bench, source_project)
    target_link = _link(bench, target_project)
    _apply(bench, source_link, _document({key: _image_app(name=source_name)}))
    target_document = _document({key: _image_app(name=target_name)})
    _apply(bench, target_link, target_document)
    route = _named(bench, "applications", source_name)
    other = _named(bench, "applications", target_name)
    control = _plan_document(bench, target_env, target_document)
    check(not control["errors"] and not control["changes"], "The target document was not unchanged before the move")
    bench.step = "Move the source application into the environment with the occupied config key"
    moved = _move(bench, route, target_env, conflict=True)
    bench.step = "Check both application records after the move attempt"
    original = bench.api("GET", f"projects/{source_project}/{source_env}")["applications"]
    target = bench.api("GET", f"projects/{target_project}/{target_env}")["applications"]
    source_records = target if moved else original
    check(any(route.endswith("/" + record["uuid"]) and record["name"] == source_name for record in source_records),
          "Application move did not preserve the source record and name")
    check(any(other.endswith("/" + record["uuid"]) and record["name"] == target_name for record in target),
          "Application move did not preserve the original target record and name")
    plan = _plan_document(bench, target_env, target_document)
    check(not plan["errors"], "The unchanged target document has plan errors after the move")
    changes = plan["changes"]
    check(not any(change["kind"] == "remove" for change in changes),
          "The unchanged target plan would delete an application")
    check(not any(change["kind"] == "rename" or change.get("path") == "name" for change in changes),
          "The unchanged target plan would rename an application")
    check(not any(change["kind"] in ("create", "replace") for change in changes),
          "The unchanged target plan would create or replace an application")
    check(not changes, "The unchanged target plan would update application settings")


def test_PRTR_05(bench):
    """Keep the source plan unchanged if a managed move is refused or recreate only a missing app."""
    host(bench)
    key, title = name(), name()
    project, source = _project(bench)
    target_project, target = _project(bench)
    document = _document({key: _image_app(name=title)})
    _apply(bench, _link(bench, project), document)
    route = _named(bench, "applications", title)
    bench.step = "Move the managed application to the other project"
    moved = _move(bench, route, target)
    target_rows = bench.api("GET", f"projects/{target_project}/{target}")["applications"]
    plan = _plan_document(bench, source, document)
    check(not plan["errors"], "The unchanged source document has plan errors after the move attempt")
    changes = plan["changes"]
    if not moved:
        check(not any(route.endswith("/" + record["uuid"]) for record in target_rows),
              "The refused application move changed the destination environment")
        check(not changes, "The unchanged source plan shows changes after the move was refused")
        return
    check(any(route.endswith("/" + record["uuid"]) for record in target_rows),
          "The moved application is missing from the destination environment")
    check(not any(change["destructive"] for change in changes),
          "The unchanged source plan would make a destructive change after the move")
    check(len(changes) == 1 and changes[0]["kind"] == "create" and changes[0]["key"] == key,
          "The unchanged source plan did not propose only creating the missing application")
