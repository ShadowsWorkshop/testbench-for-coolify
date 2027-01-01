"""Check the rows and scheduler state displayed by the dashboard."""

import json
import re
import time
from datetime import datetime

from ..bench import check, name
from ..running import host
from .test_config_resources import _link, _project
from .test_image_reports import quoted, row_id, run, sql, timestamp
from .test_page_query_results import _props
from .test_runtime_scheduler import _dispatch
from .test_status import _app, _location
from .test_variables_scope import _key, _ref, _save, _shared


def test_PRSX_43(bench, page):
    """Refresh two environments and compare the order of numeric resource names and their restart limits."""
    where = _location(bench)
    control = _location(bench)
    names = ["1100", "999", "002"]
    apps = [_app(bench, where | {"name": n}, max_restart_count=i) for i, n in enumerate(names, 1)]
    other = _app(bench, control | {"name": "999"}, max_restart_count=4)
    for env, expected in ((where, [(apps[2], 3), (apps[1], 2), (apps[0], 1)]), (control, [(other, 4)])):
        bench.step = "Refresh the environment resource list and compare UUIDs, order and flags"
        path = f"/environments/{env['environment_uuid']}/resources"
        reply = page.request.get(path, headers={"Accept": "application/json"}, max_redirects=0)
        check(reply.status == 200, f"Resource refresh HTTP {reply.status}")
        rows = reply.json()["resources"]
        check([(r["uuid"], r["maxRestartCount"]) for r in rows] == [(a.split("/")[-1], n) for a, n in expected],
              "Wrong environment, resource order or restart limit")
        check(all(r["managed"] is False and r["restartLimitReached"] is False and r["tags"] == [] for r in rows),
              "Wrong resource flags or tags")


def test_PRSX_44(bench, page):
    """Count shared variable use once per application and keep project and environment references separate."""
    where = _location(bench)
    first, second = _app(bench, where), _app(bench, where | {"name": "second"})
    project = "projects/" + where["project_uuid"]
    scope = project + "/environments/" + where["environment_uuid"]
    used, unused = _key(), _key()
    _shared(bench, scope, used, "001")
    _shared(bench, project, used, "002")
    _shared(bench, scope, unused, "003")
    _save(bench, first, _key(), _ref("environment", used))
    _save(bench, first, _key(), _ref("environment", used))
    _save(bench, first, _key(), _ref("project", used))
    _save(bench, second, _key(), _ref("environment", used))
    bench.step = "Read the distinct application counts and the unused list"
    props = _props(bench, page, "/shared-variables")
    rows = [(r["scope"], r["resources"]) for r in props["used"] if r["key"] in (used, unused)]
    check(rows == [("environment", 2), ("project", 1)], "Wrong shared resource count, scope or order")
    rows = [(r["key"], r["resources"]) for r in props["unused"] if r["key"] in (used, unused)]
    check(rows == [(unused, 0)], "Wrong unused variable set")


def test_PRSX_45(bench, page):
    """Update an existing scheduler heartbeat and compare the diagnostic and dashboard health results."""
    uuid = host(bench)
    server = row_id("servers", uuid)
    command = ["php", "artisan"] if bench.php else ["coolify"]
    times = []
    for attempt in (1, 2):
        if attempt == 2:
            time.sleep(1.1)
        _dispatch(bench, "tasks")
        bench.step = f"Read heartbeat and selected server after dispatch {attempt}"
        result = run("docker", "exec", "coolify", *command, "scheduled:diagnostics",
                     "--type=docker-cleanup", f"--server={server}", failure="Scheduler diagnostics failed")
        stamp = re.search(r"Scheduler heartbeat:\s+([0-9T:+.Z-]+)", result)
        check(stamp, "No scheduler heartbeat")
        times.append(datetime.fromisoformat(stamp[1].replace("Z", "+00:00")))
        check(re.findall(r"docker-cleanup:(\d+)", result) == [str(server)], "Wrong cleanup schedule filter")
    check(times[1] > times[0], "The second dispatch did not advance the cached heartbeat")
    bench.step = "Check server cleanup page health after the second dispatch"
    props = _props(bench, page, f"/server/{uuid}/docker-cleanup")
    check(props["cleanupStatus"]["isSchedulerHealthy"] is True, "The page did not find the scheduler heartbeat")


def test_PRSX_46(bench, page):
    """Count the changes of the last pending plan even when newer rows were skipped or superseded."""
    host(bench)
    project, env = _project(bench)
    link = _link(bench, project)
    owner = row_id("environment_config_links", link)
    stamp = quoted(timestamp())
    bench.step = "Give the project four revisions with different change arrays"
    ids = [name() for _ in range(4)]
    values = []
    histories = []
    for uuid, status, count in zip(ids, ("applied", "waiting_approval", "skipped", "superseded"), (1, 2, 0, 3)):
        paths = ["resources." + key for key in ("zulu", "alpha", "other")[:count]]
        histories.append((uuid, status, paths))
        plan = json.dumps({"changes": [{"kind": "update", "path": path} for path in paths]})
        values.append(f"({quoted(uuid)},{owner},'api',{quoted(plan)},{quoted(status)},{stamp},{stamp})")
    sql("""INSERT INTO environment_config_revisions (uuid, link_id, "trigger", plan, status, created_at, updated_at)
        VALUES """ + ",".join(values))
    bench.step = "Read all revision arrays in their original order through the API"
    revisions = bench.api("GET", f"config/links/{link}/revisions")
    actual = [(r["uuid"], r["status"], [c["path"] for c in r["plan"]["changes"]]) for r in revisions]
    check(actual == histories[::-1], "Wrong revision or change order")
    bench.step = "Check that the project badge counts only the last applicable revision"
    rows = _props(bench, page, "/project/" + project)["environments"]
    badge = next(row["config"] for row in rows if row["uuid"] == env)
    check(badge and badge["label"] == "Needs approval" and badge["title"] == "coolify.json: 2 changes need approval",
          "The project shows the wrong change array or count")
