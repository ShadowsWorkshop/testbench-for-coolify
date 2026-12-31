import json

from ..bench import check, name, wait
from ..running import host
from .test_config_resources import _document, _link, _project


def _application(**fields):
    return {
        "type": "application", "build": {"pack": "dockerimage"},
        "image": {"name": "nginx", "tag": "1.29.4-alpine"},
        "ports": {"exposes": "80"}, "settings": {"is_auto_deploy_enabled": False},
    } | fields


def _database(**fields):
    return {"type": "postgresql"} | fields


def _task(**fields):
    return {"command": "true", "frequency": "0 4 * * *", "enabled": False} | fields


def _setup(bench):
    host(bench)
    project, environment = _project(bench)
    return environment, _link(bench, project), name()


def _plan(bench, environment, key, resource):
    bench.step = "Plan the Project Config document"
    response = bench.http.post(f"environments/{environment}/config/plan",
                               json={"file": json.dumps(_document({key: resource}))})
    check(response.status_code in (200, 422), "The plan returned an unexpected HTTP status")
    return response.json()


def _apply(bench, link, key, resource):
    bench.step = "Apply the Project Config document"
    response = bench.http.post(f"config/links/{link}/apply",
                               json={"file": json.dumps(_document({key: resource}))})
    check(response.status_code in (200, 202), "Coolify did not accept the Project Config apply")
    revision = response.json()["uuid"]

    def finished():
        rows = bench.api("GET", f"config/links/{link}/revisions")
        state = next((row["status"] for row in rows if row["uuid"] == revision), None)
        return state if state not in (None, "planned", "applying") else None

    check(wait(finished, "a terminal Project Config revision", 120) == "applied",
          "Coolify did not apply the Project Config document")


def _field_error(plan, path):
    return any(error.get("path") == path for error in plan["errors"])


def _refused(bench, valid, invalid, field, message):
    environment, _, key = _setup(bench)
    check(not _plan(bench, environment, key, valid)["errors"], "The valid control did not plan successfully")
    invalid_plan = _plan(bench, environment, key, invalid)
    check(_field_error(invalid_plan, f"resources.{key}.{field}"), message)


def _changes_under(plan, group):
    return [change for change in plan["changes"] if change["kind"] != "import"
            and (change["path"] == group or str(change["path"]).startswith(group + "."))]


def _roundtrip(bench, resource, group, message):
    environment, link, key = _setup(bench)
    check(not _plan(bench, environment, key, resource)["errors"], "The initial document did not plan successfully")
    _apply(bench, link, key, resource)
    second = _plan(bench, environment, key, resource)
    check(not second["errors"], "The applied document did not plan successfully")
    check(not _changes_under(second, group), message)


def test_PRCH_01(bench):
    """Reject an invalid scheduled-task frequency before applying the file."""
    _refused(bench,
             _application(scheduled_tasks={"nightly": _task()}),
             _application(scheduled_tasks={"nightly": _task(frequency="not a schedule")}),
             "scheduled_tasks.nightly.frequency",
             "The plan accepted an invalid scheduled-task frequency")


def test_PRCH_02(bench):
    """Reject a scheduled task with a zero timeout before applying the file."""
    _refused(bench,
             _application(scheduled_tasks={"nightly": _task(timeout=30)}),
             _application(scheduled_tasks={"nightly": _task(timeout=0)}),
             "scheduled_tasks.nightly.timeout",
             "The plan accepted a scheduled task with a zero timeout")


def test_PRCH_03(bench):
    """Reject a negative application memory limit before applying the file."""
    _refused(bench, _application(limits={"memory": "128m"}),
             _application(limits={"memory": "-128m"}), "limits.memory",
             "The plan accepted a negative application memory limit")


def test_PRCH_04(bench):
    """Reject an out-of-range database host port in a port mapping."""
    _refused(bench, _database(ports={"mappings": "18942:5432"}),
             _database(ports={"mappings": "65536:5432"}), "ports.mappings",
             "The plan accepted an invalid database port mapping")


def test_PRCH_05(bench):
    """Reject a negative health check interval before applying the file."""
    valid = {"enabled": True, "type": "cmd", "command": "true", "interval": 5}
    _refused(bench, _application(health_check=valid),
             _application(health_check=valid | {"interval": -5}), "health_check.interval",
             "The plan accepted a negative health check interval")


def test_PRCH_06(bench):
    """Keep a storage key stable when its Docker volume has a different explicit name."""
    resource = _application(storages={"workspace": {"mount": "/workspace", "volume_name": name()}})
    _roundtrip(bench, resource, "storages", "The applied volume still plans a change to the storage")


def test_PRCH_07(bench):
    """Reject or normalize file content supplied for a directory mount."""
    environment, link, key = _setup(bench)
    mount = "/probe-directory"
    control = _application(files={mount: {"is_directory": True}})
    resource = _application(files={mount: {"is_directory": True, "content": "fixture"}})
    check(not _plan(bench, environment, key, control)["errors"], "The directory control did not plan successfully")
    initial = _plan(bench, environment, key, resource)
    if initial["errors"]:
        check(any(error["path"].startswith(f"resources.{key}.files.{mount}") for error in initial["errors"]),
              "The plan did not identify the conflicting directory content")
        return
    _apply(bench, link, key, resource)
    second = _plan(bench, environment, key, resource)
    check(not second["errors"], "The applied directory did not plan successfully")
    check(not _changes_under(second, "files"),
          "The applied directory still plans a file content change")


def test_PRCH_08(bench):
    """Reject or normalize a preview-only override on a database variable."""
    environment, link, key = _setup(bench)
    control = _database(env={"PROBE": {"value": "production"}})
    resource = _database(env={"PROBE": {"value": "production", "preview": {"value": "preview"}}})
    check(not _plan(bench, environment, key, control)["errors"], "The database variable control did not plan successfully")
    initial = _plan(bench, environment, key, resource)
    if initial["errors"]:
        check(any(error["path"].startswith(f"resources.{key}.env.PROBE") for error in initial["errors"]),
              "The plan did not identify the database preview override")
        return
    _apply(bench, link, key, resource)
    second = _plan(bench, environment, key, resource)
    check(not second["errors"], "The applied database variable did not plan successfully")
    check(not _changes_under(second, "env"),
          "The applied database variable still plans a preview change")


def test_PRCH_09(bench):
    """Require approval when deleting a variable's explicit preview value."""
    environment, link, key = _setup(bench)
    resource = _application(env={"PROBE": {"value": "production", "preview": {"value": "preview"}}})
    check(not _plan(bench, environment, key, resource)["errors"], "The variable control did not plan successfully")
    _apply(bench, link, key, resource)
    unchanged = _plan(bench, environment, key, resource)
    check(not unchanged["errors"] and not _changes_under(unchanged, "env"),
          "The original preview value did not settle after the apply")
    all_removed = _plan(bench, environment, key, _application(env={}))
    removals = _changes_under(all_removed, "env")
    check(not all_removed["errors"] and removals and all(change["destructive"] for change in removals),
          "Removing the last whole environment variable did not need approval")
    preview_removed = _plan(bench, environment, key, _application(env={"PROBE": {"value": "production"}}))
    edits = _changes_under(preview_removed, "env")
    check(not preview_removed["errors"] and edits, "The plan did not list the removed preview value")
    check(all(change["destructive"] for change in edits),
          "Removing the explicit preview value did not need approval")
