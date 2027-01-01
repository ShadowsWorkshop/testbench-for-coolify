"""Check the result of changes, scheduler cleanup and time-based service filters."""

import json
import os
from datetime import datetime, timedelta, timezone

from ..bench import check
from ..deployment import encoded
from .test_image_reports import quoted, row_id, run, sql
from .test_mcp import _start, _tool
from .test_page_runtime_filters import _volume, _volume_run
from .test_project_config import _application
from .test_runtime_mcp_rows import _postgres
from .test_schedules import _backup
from .test_status import _location


def test_PRSX_63(bench):
    """Refuse deletion while recovery is pending, then remove just that volume schedule and its history."""
    _, route, _ = _application(bench)
    path, _, selected = _volume(bench, route, "/first")
    _, _, other = _volume(bench, route, "/other")
    execution = _volume_run(selected, 0)
    control = _volume_run(other, 123)
    bench.step = "Mark a completed archive as waiting for container recovery"
    selector = f"WHERE uuid={quoted(execution)}"
    sql("UPDATE scheduled_volume_backup_executions SET stop_recovery_pending=TRUE " + selector)
    bench.api("DELETE", path, 409)
    schedules = f"SELECT count(*) FROM scheduled_volume_backups WHERE id IN ({selected},{other})"
    check(sql(schedules) == "2", "Refused delete lost a schedule")
    history = f"SELECT uuid FROM scheduled_volume_backup_executions WHERE uuid IN ({quoted(execution)},{quoted(control)}) ORDER BY id"
    check(sql(history).splitlines() == [execution, control], "Refused delete removed history")
    bench.step = "Clear recovery and delete the disabled schedule with no local files"
    sql("UPDATE scheduled_volume_backup_executions SET stop_recovery_pending=FALSE " + selector)
    bench.api("DELETE", path, 200)
    check(sql(schedules + f" AND id={other}") == "1" and sql(schedules) == "1", "Wrong schedule after deletion")
    check(sql(history) == control, "The wrong volume history survived")


def test_PRSX_64(bench):
    """Clean up a dangling disabled backup twice and keep the schedule with a valid database."""
    database = "databases/" + _postgres(bench, _location(bench))
    good = _backup(bench, database, "0 1 * * *", enabled=False).split("/")[-1]
    stale = _backup(bench, database, "0 2 * * *", enabled=False).split("/")[-1]
    bench.step = "Point the second schedule at a missing database"
    sql(f"UPDATE scheduled_database_backups SET database_id=2147483640 WHERE uuid={quoted(stale)}")
    command = ["php", "artisan"] if bench.php else ["coolify"]
    select = f"SELECT uuid FROM scheduled_database_backups WHERE uuid IN ({quoted(good)},{quoted(stale)}) ORDER BY id"
    check(sql(select).splitlines() == [good, stale], "Wrong initial schedule pair")
    for attempt in (1, 2):
        bench.step = f"Check the remaining backup after cleanup {attempt}"
        run("docker", "exec", "coolify", *command, "cleanup:stucked-resources", failure="Stuck resource cleanup failed")
        check(sql(select) == good, "Stuck resource cleanup kept the wrong schedule")
        check([r["uuid"] for r in bench.api("GET", database + "/backups")] == [good], "Wrong schedule in API")


def _service(bench):
    _start(bench)
    where = _location(bench)
    bench.step = "Register a stopped service with one application and one Redis part"
    compose = "services:\n  web:\n    image: nginx:1.29.4-alpine\n  cache:\n    image: redis:7.4.7-alpine\n"
    uuid = bench.api("POST", "services", 201, where | {"docker_compose_raw": encoded(compose)})["uuid"]
    return where["project_uuid"], uuid


def _check_service(bench, project, uuid, status, label):
    rows = _tool(bench, "list_services", dict(project_uuid=project))["data"]
    check([(r["uuid"], r["status"]) for r in rows] == [(uuid, status)], "Wrong service state for " + label)
    rows = _tool(bench, "list_services", dict(project_uuid=project, status="STARTING"))["data"]
    check([r["uuid"] for r in rows] == ([uuid] if status.startswith("starting") else []),
          "Wrong starting filter for " + label)


def _activity_write(statement):
    if os.environ["DATABASE"] != "sqlite":
        return sql(statement)
    # Both activity_log expression indexes call this Go function. The fixture
    # only writes text values for the two indexed keys, type_uuid and status.
    script = """
import json, sqlite3, sys

def get_text(raw, key):
    return json.loads(raw).get(key) if raw is not None else None

with sqlite3.connect("/data/coolify/sqlite/coolify.sqlite", timeout=10) as db:
    db.create_function("pg_json_get_text", 2, get_text, deterministic=True)
    for row in db.execute(sys.stdin.read()):
        print(row[0])
"""
    return run("sudo", "/usr/bin/python3", "-c", script, data=statement,
               failure="Could not write the indexed SQLite activity fixture")


def test_PRSX_65(bench):
    """Apply the ten and fifteen minute service timeouts to the same activity age and fall back to creation time."""
    project, uuid = _service(bench)
    bench.step = "Prepare a service activity with a twelve-minute-old update"
    now = datetime.now(timezone.utc)

    def ago(minutes):
        return quoted((now - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S"))

    def properties(status):
        return quoted(json.dumps(dict(type_uuid=uuid, status=status)))

    activity = _activity_write(f"""INSERT INTO activity_log (log_name,description,properties,created_at,updated_at)
        VALUES ('default','[]',{properties("queued")},{ago(20)},{ago(12)}) RETURNING id""")
    check(activity.isdecimal(), "Missing fixture activity ID")
    _check_service(bench, project, uuid, "exited", "expired queued operation")
    where = f"WHERE id={activity}"
    _activity_write(f"UPDATE activity_log SET properties={properties('in_progress')} {where}")
    _check_service(bench, project, uuid, "starting:unhealthy", "active operation")
    _activity_write(f"UPDATE activity_log SET updated_at=NULL {where}")
    _check_service(bench, project, uuid, "exited", "expired creation time")
    _activity_write(f"UPDATE activity_log SET properties={properties('queued')},created_at={ago(3)} {where}")
    _check_service(bench, project, uuid, "starting:unhealthy", "recent creation time")


def test_PRSX_66(bench):
    """Combine two service parts and omit excluded and removed database rows from status aggregation."""
    project, uuid = _service(bench)
    owner = row_id("services", uuid)
    bench.step = "Give the service one running application and one stopped database"
    sql(f"UPDATE service_applications SET status='running:healthy' WHERE service_id={owner}")
    selector = f"WHERE service_id={owner}"
    sql("UPDATE service_databases SET status='exited', exclude_from_status=FALSE " + selector)
    _check_service(bench, project, uuid, "degraded:unhealthy", "both parts")
    sql("UPDATE service_databases SET exclude_from_status=TRUE " + selector)
    _check_service(bench, project, uuid, "running:healthy", "excluded database")
    sql("UPDATE service_databases SET exclude_from_status=FALSE, is_removed_from_compose=TRUE " + selector)
    _check_service(bench, project, uuid, "running:healthy", "removed database")
