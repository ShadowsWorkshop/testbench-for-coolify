"""Compare existing resources before import and after a description-only coolify.json update."""

import json

from ..bench import check, name, wait
from ..deployment import encoded
from ..running import inspect
from .test_compose_apps import COMPOSE, IMAGE, Repository, part
from .test_compose_apps import git_http  # noqa: F401
from .test_config_resources import _apply, _export, _link, _plan
from .test_databases import _backup
from .test_running_compose import volume_at
from .test_running_databases import POSTGRES, _published
from .test_service_edits import _domain, _edit, _part, _url
from .test_status import NGINX, _deployment, _location
from .test_storage_backups import _volume
from .test_variables_scope import _key, _ref, _save, _service_start, _shared


def _snapshot(bench, route, containers, children, schedules):
    """Keep values in memory. Report only column names, never map keys inside user data."""
    row = bench.api("GET", route)
    state = {"resource": row}
    if isinstance(row.get("docker_compose_domains"), str) and row["docker_compose_domains"]:
        row["docker_compose_domains"] = json.loads(row["docker_compose_domains"])
    if isinstance(row.get("settings"), dict):
        state["settings"] = row.pop("settings")
    groups = {}
    for path in children:
        rows = bench.api("GET", route + "/" + path)
        if path == "storages":
            groups["file_storages"] = rows["file_storages"]
            groups["persistent_storages"] = rows["persistent_storages"]
        else:
            groups[path] = rows
    for path, rows in groups.items():
        # Compare whole columns by record identity, independent of response order.
        rows = rows or []
        state[path] = {field: {item["uuid"]: item.get(field) for item in rows}
                       for field in {key for item in rows for key in item}}
    for label, path in schedules.items():
        storage = path.split("/")[-2]
        check(storage in state["persistent_storages"].get("uuid", {}), "persistent_storages.uuid")
        response = bench.http.get(path)
        check(response.status_code in (200, 404), "Could not read the backup schedule")
        state[label] = response.json() if response.status_code == 200 else {}
    for index, container in enumerate(containers):
        current = inspect(container)
        check(current and current["State"]["Running"], "Docker.State.Running")
        for field in ("Config", "HostConfig", "NetworkSettings", "State"):
            state[f"Docker[{index}].{field}"] = current.pop(field)
        # Health check times and logs change even while the configuration stays the same.
        state[f"Docker[{index}].State"].pop("Health", None)
        state[f"Docker[{index}]"] = current
    return state


def _changed(before, after):
    # Import assigns config_key. Timestamps, computed status and config bookkeeping can also change.
    skip = {"created_at", "updated_at", "last_online_at", "config_meta", "config_key", "config_hash",
            "status", "server_status", "order"}
    changed = set()
    for group in before.keys() | after.keys():
        old, new = before.get(group, {}), after.get(group, {})
        if group.endswith("_backup") and old.get("uuid") != new.get("uuid"):
            changed.add(group + ".uuid")
            continue
        changed.update(group + "." + key for key in (old.keys() | new.keys()) - skip
                       if key not in old or key not in new or old[key] != new[key])
    return changed


def _roundtrip(bench, capsys, where, route, containers, children, schedules=None):
    environment = where["environment_uuid"]
    link = _link(bench, where["project_uuid"])
    bench.step = "Read the original API fields and container settings"
    schedules = schedules or {}

    def snapshot():
        return _snapshot(bench, route, containers, children, schedules)

    before = snapshot()
    document = _export(bench, environment, 1)
    entry = next(iter(document["resources"].values()))
    plan = _plan(bench, environment, document)
    if plan["errors"]:
        # Isolate a rejected field with a plan only. Never apply the control document.
        if any(e["path"].endswith(".env.logging.level.root") for e in plan["errors"]):
            entry["env"]["logging_level_root"] = entry["env"].pop("logging.level.root")
            reason = "The plan refused the exported dotted envs.key"
        elif any(e["path"].endswith(".services.retired") for e in plan["errors"]):
            entry["services"].pop("retired")
            reason = "The plan refused the removed part's exported services.human_name"
        else:
            check(False, "The plan rejected the export")
        control = _plan(bench, environment, document)
        check(not control["errors"], "The control plan also rejected the export")
        changes = _changed(before, snapshot())
        check(False, ", ".join([reason, *sorted(changes)]))
    check([c["kind"] for c in plan["changes"]] == ["import"], "The export did not plan just the import")
    check(not plan.get("destructive") and not plan.get("warnings"), "The import plan gave a warning")
    _apply(bench, link, document)
    imported = snapshot()
    check(all(imported[label].get("uuid") == before[label].get("uuid") for label in schedules),
          "Import changed storage_backups.uuid")

    document["environments"]["production"].pop("import", None)
    entry["description"] = name()
    plan = _plan(bench, environment, document)
    check(not plan["errors"] and [(c["kind"], c["path"]) for c in plan["changes"]] == [("update", "description")],
          "The plan did not show only description")
    check(not plan.get("destructive") and not plan.get("warnings"), "The description plan gave a warning")
    _apply(bench, link, document)
    bench.step = "Compare the API fields and Docker settings after the description edit"
    after = snapshot()
    check(after["resource"].get("description") == entry["description"], "resource.description")
    changes = _changed(before, imported) | (_changed(imported, after) - {"resource.description"})
    with capsys.disabled():
        if changes:
            print(", ".join(sorted(changes)))
    check(not any(field.startswith("Docker[") for field in changes), ", ".join(sorted(changes)))
    return before, after, changes


def test_PRCR_04(bench, capsys, git_http, tmp_path):
    """Import a deployed Compose application with two domains and a dotted runtime variable name."""
    where = _location(bench)
    repo = Repository(git_http, tmp_path / "checkout")
    ports = {"web": 8080, "worker": 8081}
    compose = "services:\n" + "".join(
        f"  {service}:\n    image: {IMAGE}\n    init: true\n    command: [python, -m, http.server, '{port}']\n"
        for service, port in ports.items())
    repo.publish({COMPOSE: compose})
    domains = [{"name": service, "domain": f"http://{name()}.127.0.0.1.sslip.io:{port}"}
               for service, port in ports.items()]
    bench.step = "Register a public Compose application with a domain for each part"
    app = bench.api("POST", "applications/public", 201, where | dict(
        git_repository=repo.url, git_branch="main", build_pack="dockercompose",
        docker_compose_location="/" + COMPOSE, docker_compose_domains=domains,
        is_git_shallow_clone_enabled=False, instant_deploy=False, is_auto_deploy_enabled=False,
        autogenerate_domain=False,
    ))["uuid"]
    route = "applications/" + app
    bench.step = "Save a dotted runtime key and a separate build-only variable"
    bench.api("POST", route + "/envs", 201, dict(
        key="logging.level.root", value="INFO", is_runtime=True, is_buildtime=False))
    bench.api("POST", route + "/envs", 201, dict(
        key="BENCH_BUILD", value=name(), is_runtime=False, is_buildtime=True))
    _deployment(bench, route)
    containers = [part(bench, app, service)["Id"] for service in ports]
    saved = bench.api("GET", route)["docker_compose_domains"]
    if isinstance(saved, str):
        saved = json.loads(saved)
    check(isinstance(saved, dict) and set(saved) == set(ports), "resource.docker_compose_domains")
    rows = [r for r in bench.api("GET", route + "/envs") if not r["is_preview"]]
    check(any(r["key"] == "logging.level.root" and r["is_runtime"] for r in rows), "envs.key")
    check(any(r["key"] == "BENCH_BUILD" and r["is_buildtime"] and not r["is_runtime"] for r in rows),
          "envs.is_buildtime, envs.is_runtime")
    # ValidationPatterns.php:118 permits dots. ConfigParser.php:18,226 and parser.go:29,243 reject them.
    before, after, changes = _roundtrip(bench, capsys, where, route, containers, ["envs"])
    check(before["envs"]["key"] == after["envs"]["key"]
          and not changes.intersection({"envs.value", "envs.is_buildtime", "envs.is_runtime"})
          and before["resource"]["docker_compose_domains"] == after["resource"]["docker_compose_domains"],
          ", ".join(sorted(changes)))


def test_PRCR_05(bench, capsys):
    """Import a running service after removing a part that had a custom display name."""
    where = _location(bench)
    compose = f"services:\n  web:\n    image: {NGINX}\n    volumes:\n      - ./uploads:/uploads\n"
    original = compose + f"  retired:\n    image: {NGINX}\n"
    bench.step = "Give the second service part a display name and remove it from Compose"
    route = "services/" + bench.api("POST", "services", 201, where | dict(
        docker_compose_raw=encoded(original), instant_deploy=False))["uuid"]
    retired = _part(bench, route, "retired")
    bench.api("PATCH", retired, 200, {"human_name": "Background worker"})
    _edit(bench, route, compose)
    check("retired:" not in bench.api("GET", route)["docker_compose_raw"], "resource.docker_compose_raw")
    domain = _url()
    _domain(bench, route, "web", domain)
    web = _part(bench, route, "web")
    bench.api("PATCH", web, 200, {"is_gzip_enabled": False, "is_stripprefix_enabled": False})
    key, marker = _key(), name()
    _shared(bench, "projects/" + where["project_uuid"], key, marker)
    _save(bench, route, "BENCH_SHARED", _ref("project", key))
    _save(bench, route, "BENCH_TEXT", "first\nsecond", is_multiline=True, is_literal=True)
    current = _service_start(bench, route, ["web"])["web"]
    check(any(m["Destination"] == "/uploads" and m["Type"] == "bind" for m in current["Mounts"]),
          "Docker.Mounts")
    check(bench.api("GET", web)["fqdn"] == domain, "applications.fqdn")
    # ServiceAdapter.php:291-300 and export/read.go:151-163 also read removed parts.
    # The plan checks these against only the current Compose names.
    _, _, changes = _roundtrip(bench, capsys, where, route, [current["Id"]], ["envs", "applications", "storages"])
    check(not changes.intersection({"applications.fqdn", "applications.is_gzip_enabled",
                                   "applications.is_stripprefix_enabled", "envs.value", "envs.real_value",
                                   "envs.is_literal", "envs.is_multiline", "file_storages.mount_path"}),
          ", ".join(sorted(changes)))


def _two_schedules(bench, route, mounts):
    bench.step = "Save different schedules for the two mounts and read both back"
    schedules = {label: _volume(bench, route, mount) for label, mount in mounts.items()}
    saved = {}
    for index, (label, path) in enumerate(schedules.items()):
        data = dict(enabled=True, save_s3=False, frequency=("17 1 4 5 *", "37 3 6 8 *")[index],
                    retention_amount_locally=(3, 8)[index])
        saved[label] = bench.api("PUT", path, 201, data)["uuid"]
    check(len(set(saved.values())) == 2, "storage_backups.uuid")
    for label, path in schedules.items():
        check(bench.api("GET", path)["uuid"] == saved[label], "storage_backups.uuid")
    return schedules


def test_PRCR_06(bench, capsys):
    """Keep both backup schedules on a shared service volume when only the description changes."""
    where = _location(bench)
    compose = f"""services:
  web:
    image: {NGINX}
    volumes:
      - shared:/uploads
      - ./settings:/settings
  worker:
    image: {NGINX}
    volumes:
      - shared:/data
volumes:
  shared:
"""
    route = "services/" + bench.api("POST", "services", 201, where | dict(
        docker_compose_raw=encoded(compose), instant_deploy=False))["uuid"]
    _domain(bench, route, "web", _url())
    key = _key()
    _shared(bench, "projects/" + where["project_uuid"], key, name())
    _save(bench, route, "BENCH_SHARED", _ref("project", key), compose_services=["web"])
    _save(bench, route, "BENCH_TEXT", "first\nsecond", is_multiline=True, is_literal=True)
    parts = _service_start(bench, route, ["web", "worker"])
    shared = volume_at(parts["web"], "/uploads")
    check(shared and volume_at(parts["worker"], "/data") == shared, "Docker.Mounts")
    schedules = _two_schedules(bench, route, {"web_backup": "/uploads", "worker_backup": "/data"})
    # One entry per volume in the file. The plan must not silently discard another existing schedule.
    # StorageBackups.php:85-86,295-298 and write_children.go:542 remove it during an unrelated edit.
    before, after, changes = _roundtrip(bench, capsys, where, route, [p["Id"] for p in parts.values()],
                                       ["applications", "envs", "storages"], schedules)
    check(all(after[label].get("uuid") == before[label]["uuid"] for label in schedules),
          "Description edit removed storage_backups.uuid")
    check(not any(field.startswith(("web_backup.", "worker_backup.", "file_storages.", "envs."))
                  or field == "applications.fqdn" for field in changes), ", ".join(sorted(changes)))


def test_PRCR_07(bench, capsys):
    """Keep separate backup schedules for two different PostgreSQL volumes with the same short name."""
    where = _location(bench)
    port = 18671
    bench.step = "Create PostgreSQL with a public port, custom configuration and limits"
    database = bench.api("POST", "databases/postgresql", 201, where | dict(
        image=POSTGRES, is_public=True, public_port=port, public_port_timeout=180,
        postgres_conf=encoded("max_connections = 75\n"), limits_cpus="0.75", limits_cpu_shares=384,
        limits_memory="512M", limits_memory_swap="768M", instant_deploy=False,
    ))["uuid"]
    route = "databases/" + database
    data = "/var/lib/postgresql/data"
    # The default name ends in the UUID. The API puts that UUID first on the second volume.
    # PersistentStorages.php:142-148 and export/children.go:217-224 strip either form.
    bench.step = "Add a volume for the PostgreSQL archive through the storage API"
    bench.api("POST", route + "/storages", 201,
              dict(type="persistent", name="postgres-data", mount_path="/archive"))
    _backup(bench, route, enabled=True, save_s3=False, frequency="13 2 3 6 *", timeout=900,
            database_backup_retention_amount_locally=5, database_backup_retention_days_locally=12)
    bench.step = "Start PostgreSQL and check the two different Docker volumes and the proxy"
    bench.api("POST", route + "/start", 200, {})

    def ready():
        row = inspect(database)
        if row and row["State"].get("Health", {}).get("Status") == "healthy" and _published(database) == {f"{port}/tcp"}:
            return row
        return None

    current = wait(ready, "a healthy database and public proxy", 100)
    volumes = [volume_at(current, path) for path in (data, "/archive")]
    check(all(volumes) and len(set(volumes)) == 2, "Docker.Mounts")
    schedules = _two_schedules(bench, route, {"data_backup": data, "archive_backup": "/archive"})
    before, after, changes = _roundtrip(bench, capsys, where, route, [current["Id"], database + "-proxy"],
                                       ["envs", "storages", "backups"], schedules)
    check(all(after[label].get("uuid") == before[label]["uuid"] for label in schedules),
          "Description edit removed storage_backups.uuid from a separate Docker volume")
    check(not any(field.startswith(("data_backup.", "archive_backup.", "backups.", "persistent_storages.",
                                    "resource.limits_", "resource.public_", "resource.postgres_"))
                  or field == "resource.is_public" for field in changes), ", ".join(sorted(changes)))
