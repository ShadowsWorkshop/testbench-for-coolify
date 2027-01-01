"""Exercise scheduler commands and check their persistent effects on a disposable runner."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from ..bench import check, name, wait
from ..running import application, host
from .test_image_reports import quoted, row_id, run, sql, timestamp
from .test_project_config import _application
from .test_schedules import _backup, _history, _outcome, _task


def _dispatch(bench, kind):
    bench.step = "Dispatch " + kind + " through the scheduler"
    command = ["php", "artisan"] if bench.php else ["coolify"]
    run("docker", "exec", "coolify", *command, "scheduled:dispatch", "--type=" + kind,
        failure="The scheduler command did not finish")


def _ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S")


def test_PRSX_37(bench):
    """Report a missed task once after one hour, keeping the newer delivery in the queue."""
    _, route, _ = _application(bench)
    task = _task(bench, route, "true", enabled=False)
    owner = row_id("scheduled_tasks", task.split("/")[-1])
    bench.step = "Create two enqueued deliveries on opposite sides of the one-hour cutoff"
    ids = [name(), name()]
    for uuid, age in zip(ids, [65, 50]):
        date = quoted(_ago(age))
        sql(f"""INSERT INTO scheduled_job_deliveries
            (uuid,schedule_key,scheduled_for,job_type,resource_id,payload,status,enqueued_at,created_at,updated_at)
            VALUES ({quoted(uuid)},'scheduled-task:{owner}',{date},'scheduled-task',{owner},'[]','enqueued',
                    {date},{date},{date})""")
    for attempt in (1, 2):
        _dispatch(bench, "tasks")
        bench.step = f"Read recovered and pending task state after dispatch {attempt}"
        result = sql(f"SELECT status FROM scheduled_job_deliveries WHERE resource_id={owner} "
                     "AND job_type='scheduled-task' ORDER BY scheduled_for")
        check(result.splitlines() == ["failed", "enqueued"], "Wrong stale delivery or recent delivery state")
        rows = _history(bench, task)
        check([r["status"] for r in rows] == ["failed"], f"Expected one missed execution, got {len(rows)}")


def test_PRSX_38(bench):
    """Keep the schedule of a soft-deleted database but remove a dangling schedule."""
    server = host(bench)
    project = bench.project()
    uuid = bench.api("POST", "databases/postgresql", 201, dict(server_uuid=server, project_uuid=project,
                     environment_name="production", name=name(), image="postgres:15.15-alpine"))["uuid"]
    database = row_id("standalone_postgresqls", uuid)
    path = "databases/" + uuid
    later = datetime.now(timezone.utc) + timedelta(days=7)
    first = _backup(bench, path, f"7 1 {later.day} {later.month} *").split("/")[-1]
    second = _backup(bench, path, f"8 1 {later.day} {later.month} *").split("/")[-1]
    bench.step = "Model one deletion in progress and a second backup whose owner is gone"
    sql(f"UPDATE scheduled_database_backups SET database_id=2147483640 WHERE uuid={quoted(second)}")
    sql(f"UPDATE standalone_postgresqls SET deleted_at={quoted(timestamp())} WHERE id={database}")
    try:
        _dispatch(bench, "backups")
        bench.step = "Check retained schedules by UUID"
        records = sql(f"SELECT uuid FROM scheduled_database_backups WHERE uuid IN ({quoted(first)},{quoted(second)})")
        check(records == first, "Expected only the soft-deleted owner's schedule")
    finally:
        sql(f"UPDATE standalone_postgresqls SET deleted_at=NULL WHERE id={database}")
        sql(f"UPDATE scheduled_database_backups SET enabled=FALSE WHERE uuid IN ({quoted(first)},{quoted(second)})")


def test_PRSX_39(bench):
    """Recover an interrupted cleanup while leaving the recent running record unchanged."""
    server = row_id("servers", host(bench))
    bench.step = "Seed expired and recent cleanup records without starting a Docker prune"
    selector = f"WHERE server_id={server}"
    previous = sql("SELECT docker_cleanup_frequency FROM server_settings " + selector)
    later = datetime.now(timezone.utc) + timedelta(days=7)
    sql(f"UPDATE server_settings SET docker_cleanup_frequency='0 1 {later.day} {later.month} *' {selector}")
    ids = [name(), name()]
    try:
        for uuid, age in zip(ids, [20, 1]):
            date = quoted(_ago(age))
            sql(f"""INSERT INTO docker_cleanup_executions (uuid,server_id,status,created_at,updated_at)
                VALUES ({quoted(uuid)},{server},'running',{date},{date})""")
        _dispatch(bench, "docker-cleanups")
        bench.step = "Check the cleanup lock duration and completion timestamp"
        rows = sql("SELECT status || CASE WHEN finished_at IS NULL THEN '-open' ELSE '-closed' END "
                   f"FROM docker_cleanup_executions WHERE uuid IN ({quoted(ids[0])},{quoted(ids[1])}) ORDER BY id")
        check(rows.splitlines() == ["failed-closed", "running-open"], "Wrong cleanup recovery or timestamp")
    finally:
        sql(f"UPDATE server_settings SET docker_cleanup_frequency={quoted(previous)} {selector}")
        sql(f"DELETE FROM docker_cleanup_executions WHERE uuid IN ({quoted(ids[0])},{quoted(ids[1])})")


def test_PRSX_40(bench):
    """Dispatch an hourly task twice in its catch-up window and create exactly one execution."""
    app, _, _ = application(bench)
    bench.step = "Wait for the running application"
    wait(lambda: bench.api("GET", app)["status"].startswith("running"), "running fixture", 40)
    due = (datetime.now(timezone.utc) - timedelta(minutes=2)).replace(second=0, microsecond=0)
    schedule = f"{due.minute} * * * *"
    other = _task(bench, app, "true", schedule, enabled=False)
    task = _task(bench, app, "true", schedule)
    task_id = row_id("scheduled_tasks", task.split("/")[-1])
    try:
        _dispatch(bench, "tasks")
        _outcome(bench, task, timeout=45)
        _dispatch(bench, "tasks")
        bench.step = "Compare the recorded UTC occurrence and task history after the second dispatch"
        states = sql(f"SELECT last_scheduled_for FROM scheduled_job_states WHERE schedule_key='scheduled-task:{task_id}'")
        check(len(states.splitlines()) == 1 and states[:19].replace("T", " ") == due.strftime("%Y-%m-%d %H:%M:%S"),
              "Wrong time or duplicate state for the hourly task")
        check([row["status"] for row in _history(bench, task)] == ["success"], "Hourly task did not run exactly once")
        check(not _history(bench, other), "The disabled task ran")
    finally:
        bench.api("PATCH", task, 200, {"enabled": False})


def test_PRSX_41(bench):
    """Advance the previous minute state of a stopped application without executing its task."""
    _, app, _ = _application(bench)
    task = _task(bench, app, "true", enabled=False)
    task_id = row_id("scheduled_tasks", task.split("/")[-1])
    key = f"scheduled-task:{task_id}"
    old = quoted(_ago(6))
    bench.step = "Give the minute task an older existing state row"
    uuid = name()
    sql(f"""INSERT INTO scheduled_job_states (uuid,schedule_key,last_scheduled_for,created_at,updated_at)
        VALUES ({quoted(uuid)},{quoted(key)},{old},{old},{old})""")
    before = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    bench.api("PATCH", task, 200, {"enabled": True})
    try:
        _dispatch(bench, "tasks")
        _dispatch(bench, "tasks")
        bench.step = "Check the existing row advanced instead of inserting a duplicate"
        stamp = sql(f"SELECT last_scheduled_for FROM scheduled_job_states WHERE schedule_key={quoted(key)} "
                    f"AND uuid={quoted(uuid)}")
        valid = [before.strftime("%Y-%m-%d %H:%M:%S"), datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:00")]
        check(stamp[:19].replace("T", " ") in valid, "The existing minute state did not advance")
        check(not _history(bench, task), "The stopped application ran its task")
    finally:
        bench.api("PATCH", task, 200, {"enabled": False})


def test_PRSX_42(bench):
    """Race two first reads of an empty notification setting and keep exactly one disabled row."""
    bench.step = "Select an unused channel on the disposable runner"
    for channel in ("gotify", "ntfy", "pushover", "slack", "discord", "telegram", "webhook"):
        table = channel + "_notification_settings"
        if not sql(f"SELECT id FROM {table} WHERE team_id=0"):
            break
    else:
        pytest.skip("no_empty_notification_setting")
    path = "notifications/" + channel
    barrier = Barrier(2)

    def read(_):
        barrier.wait(timeout=10)
        response = bench.http.get(path)
        check(response.status_code == 200, f"Settings HTTP {response.status_code}")
        return response.json()["id"]

    bench.step = "Read the empty channel twice concurrently"
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(read, range(2)))
    stored = sql(f"SELECT id FROM {table} WHERE team_id=0")
    check(stored.isdecimal() and list(map(str, ids)) == [stored, stored], "First reads returned different IDs")
    settings = bench.api("GET", path)
    check(str(settings["id"]) == stored and settings[channel + "_enabled"] is False, "Wrong saved defaults")
