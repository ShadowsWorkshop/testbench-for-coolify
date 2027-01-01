"""Check API projections and retention on the isolated runner database."""

from datetime import datetime, timezone

from ..bench import check, name
from .test_image_reports import quoted, row_id, run, sql, timestamp
from .test_project_config import _application, _entry, _export
from .test_variables_scope import _key, _ref, _shared


def test_PRSX_20(bench):
    """Resolve an edited environment variable after a bulk update without changing its other scope."""
    project, route, env = _application(bench)
    key = _key()
    parent = f"projects/{project}"
    _shared(bench, parent, key, "project")
    endpoint = _shared(bench, f"{parent}/environments/{env}", key, "initial")
    bench.api("PATCH", endpoint, 200, {"value": "edited"})
    bench.step = "Bulk save numeric text and two variables with the same key in different scopes"
    values = [("SX_SCOPE", _ref("environment", key)), ("SX_PARENT", _ref("project", key)), ("SX_NUMBER", "007")]

    def save(pairs):
        data = [dict(key=k, value=v, is_runtime=True, is_buildtime=False) for k, v in pairs]
        bench.api("PATCH", route + "/envs/bulk", 201, {"data": data})

    save(values)
    save([("SX_NUMBER", "008")])
    bench.step = "Read production variables in insertion order with resolved values"
    rows = [r for r in bench.api("GET", route + "/envs") if r["key"].startswith("SX_") and not r["is_preview"]]
    check([r["key"] for r in rows] == [k for k, _ in values], "Wrong production keys or order")
    check([r["real_value"] for r in rows] == ["edited", "project", "008"], "Wrong scope or numeric text")
    check(all(r["is_runtime"] is True and r["is_buildtime"] is False and r["is_preview"] is False for r in rows),
          "Variable flags must be JSON booleans")


def _tasks(bench):
    _, app, environment = _application(bench)
    path = app + "/scheduled-tasks"
    bench.step = "Create two disabled tasks in reverse name order"
    ids = {}
    for title in ("zulu", "alpha"):
        data = dict(name=title, command="echo " + title, frequency="0 3 * * *", enabled=False,
                    use_shell=False, timeout=111)
        ids[title] = bench.api("POST", path, 201, data)["uuid"]
    return path, environment, ids


def test_PRSX_21(bench):
    """List disabled scheduled tasks by name and preserve boolean, integer and NULL fields."""
    path, _, ids = _tasks(bench)
    bench.step = "Read task projections for the application"
    rows = bench.api("GET", path)
    check([r["uuid"] for r in rows] == [ids["alpha"], ids["zulu"]], "Wrong task order")
    check(all(r["enabled"] is False and r["use_shell"] is False and r["timeout"] == 111
              and r["failing_since"] is None for r in rows), "Wrong task booleans, timeout or NULL timestamp")


def _executions(bench, ids, ages):
    bench.step = "Seed task history in the disposable database"
    task = row_id("scheduled_tasks", ids["alpha"])
    other = row_id("scheduled_tasks", ids["zulu"])
    uuids = [name() for _ in ages]
    start = timestamp()
    values = []
    for i, (uuid, age) in enumerate(zip(uuids, ages, strict=True)):
        created = timestamp(age) if age else start
        values.append(f"({quoted(uuid)},{task},'success','{created}','{created}',{i},1.25)")
    values.append(f"({quoted(name())},{other},'success','{start}','{start}',0,2)")
    sql("""INSERT INTO scheduled_task_executions
        (uuid,scheduled_task_id,status,created_at,updated_at,retry_count,duration) VALUES """ + ",".join(values))
    return uuids, start


def test_PRSX_22(bench):
    """Page task executions with tied UTC dates and exclude rows from the other task."""
    path, _, ids = _tasks(bench)
    uuids, start = _executions(bench, ids, [0, -1, 0, 0, 0])
    bench.step = "Read the middle two executions with a tied timestamp"
    route = f"{path}/{ids['alpha']}/executions"
    reply = bench.http.get(route, params={"per_page": 2, "page": 2})
    check(reply.status_code == 200, f"Task execution HTTP {reply.status_code}")
    check(reply.headers.get("X-Total-Count") == "5", "Wrong task execution count")
    rows = reply.json()
    check([r["uuid"] for r in rows] == [uuids[2], uuids[0]], "Wrong execution page or tie order")
    expected = datetime.fromisoformat(start).replace(tzinfo=timezone.utc)
    check(all(datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) == expected and
              r["started_at"] is None and r["duration"] == 1.25 for r in rows),
          "Wrong execution time, NULL start or decimal duration")


def test_PRSX_23(bench):
    """Export an application with both disabled tasks and the correct nondefault settings."""
    _, environment, _ = _tasks(bench)
    entry = _entry(_export(bench, environment))
    tasks = entry.get("scheduled_tasks", {})
    check(list(tasks) == ["alpha", "zulu"], "Missing or unsorted task keys in export")
    for title, task in tasks.items():
        check(task.get("command") == "echo " + title and task.get("timeout") == 111 and
              task.get("enabled") is False and task.get("use_shell") is False, "Export lost a task setting")


def test_PRSX_24(bench):
    """Preview and run database cleanup and check the task and audit retention periods separately."""
    path, _, ids = _tasks(bench)
    uuids, _ = _executions(bench, ids, [-8, -6, -3])
    tag = name()
    rows = [f"(0,'fixture.cleanup','api','updated','user',{quoted(tag + str(i))},'{timestamp(-days)}')"
            for i, days in enumerate((91, 89, 8))]
    sql("INSERT INTO audit_events (team_id,event,source,action,actor_type,description,created_at) VALUES " + ",".join(rows))
    ctl = ["php", "artisan"] if bench.php else ["coolify"]
    command = ["docker", "exec", "coolify", *ctl, "cleanup:database", "--keep-days=7"]
    for delete in (False, True):
        bench.step = "Delete expired records" if delete else "Preview database cleanup"
        run(*command, *(["--yes"] if delete else []), failure="Cleanup command did not finish successfully")
        records = bench.api("GET", f"{path}/{ids['alpha']}/executions")
        check([r["uuid"] for r in records] == uuids[int(delete):][::-1], "Unexpected retained task executions")
        events = bench.api("GET", f"audit-events?search={tag}")
        expected = [tag + str(i) for i in range(2, int(delete)-1, -1)]
        check([r["description"] for r in events] == expected, "Unexpected retained audit events")
