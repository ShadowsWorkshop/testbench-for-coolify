"""Read the same dashboard data requested by the resource pages and their history controls."""

from urllib.parse import urlencode

from ..bench import check, name
from ..deployment import create
from ..running import host
from .test_config_resources import _project
from .test_image_reports import quoted, row_id, sql
from .test_page_query_results import _props
from .test_query_results import _executions, _tasks
from .test_runtime_mcp_rows import _postgres, _runs
from .test_schedules import _backup
from .test_status import _location
from .test_variables_scope import _save
from .test_volume_restore import _schedule


def _environment(bench):
    host(bench)
    _, app, path, _ = create(bench)
    return "applications/" + app, path + "/environment-variables"


def test_PRSX_55(bench, page):
    """Match a literal underscore and combine runtime and literal filters before paging by descending key."""
    route, path = _environment(bench)
    for key in ("SX_A", "SXXA", "SX_Z", "SX_B", "SX_C"):
        _save(bench, route, key, "123", is_literal=key != "SX_B", is_runtime=key != "SX_C", is_buildtime=True)
    filters = {"env_filters[0]": "runtime", "env_filters[1]": "literal", "env_scope": "production",
               "env_per_page": 1, "env_sort": "name_desc", "env_search": "sx_"}
    for number, expected in ((1, "SX_Z"), (2, "SX_A")):
        bench.step = f"Read filtered environment page {number}"
        data = _props(bench, page, path, env_page=number, **filters)["sectionProps"]["table"]
        check((data["total"], data["lastPage"], data["currentPage"]) == (2, 2, number), "Wrong variable count")
        check([r["env"]["key"] for r in data["rows"]] == [expected], "Wrong escaped search or filter order")
        item = data["rows"][0]["env"]
        check(item["isRuntime"] is True and item["isLiteral"] is True and item["isPreview"] is False,
              "Wrong variable flags")


def test_PRSX_56(bench, page):
    """Put missing required variables ahead of ordinary and filled required keys across the page cut."""
    route, path = _environment(bench)
    for key in ("REQ_A", "REQ_B", "REQ_Z"):
        _save(bench, route, key, "filled")
    bench.step = "Mark two production keys as required and leave only one without a value"
    owner = row_id("applications", route.split("/")[-1])
    sql(rf"""UPDATE environment_variables SET is_required=TRUE, value=CASE WHEN key='REQ_Z' THEN NULL ELSE value END
        WHERE resourceable_type='App\Models\Application' AND resourceable_id={owner} AND NOT is_preview
        AND key IN ('REQ_B','REQ_Z')""")
    seen = []
    for number in (1, 2):
        bench.step = f"Compare required flags and priority on page {number}"
        data = _props(bench, page, path, env_page=number, env_search="req", env_scope="production",
                      env_sort="name_asc", env_per_page=2)["sectionProps"]["table"]
        check(data["total"] == 3 and data["lastPage"] == 2, "Wrong required variable page count")
        seen.extend(row["env"] for row in data["rows"])
    check([r["key"] for r in seen] == ["REQ_Z", "REQ_A", "REQ_B"], "Wrong missing variable priority")
    check(all(r["isRequired"] is (i != 1) and r["isReallyRequired"] is (i == 0) for i, r in enumerate(seen)),
          "Wrong required or missing flags")


def test_PRSX_57(bench, page):
    """Open the second task by UUID and show the latest execution for each task."""
    task_path, env, ids = _tasks(bench)
    app = task_path.split("/")[1]
    project = sql(f"SELECT p.uuid FROM projects p JOIN environments e ON e.project_id=p.id WHERE e.uuid={quoted(env)}")
    executions, _ = _executions(bench, ids, [-2, 0])
    sql(f"UPDATE scheduled_task_executions SET status='failed' WHERE uuid={quoted(executions[1])}")
    bench.step = "Open a task from its dashboard link"
    path = f"/project/{project}/environment/{env}/application/{app}/scheduled-tasks"
    data = _props(bench, page, path, task_uuid=ids["zulu"])["sectionProps"]
    check(data["openTask"] == ids["zulu"] and data["isRunning"] is False, "Wrong selected task or app state")
    rows = data["tasks"]
    check([(r["uuid"], r["status"]) for r in rows] == [(ids["alpha"], "failed"), (ids["zulu"], "success")],
          "Wrong task order or latest status")
    check(all(r["enabled"] is False and r["useShell"] is False for r in rows), "Task flags are not booleans")


def _poll(browser, path, **params):
    reply = browser.request.get(path + "?" + urlencode(params), headers={"Accept": "application/json"}, max_redirects=0)
    check(reply.status == 200, f"Backup history HTTP {reply.status}")
    return reply.json()


def test_PRSX_58(bench, page):
    """Sort two backup schedules by numeric size and place missing sizes on the correct page in each direction."""
    uuid = _postgres(bench, _location(bench))
    first = _backup(bench, "databases/" + uuid, "0 1 * * *", enabled=False)
    second = _backup(bench, "databases/" + uuid, "0 2 * * *", enabled=False)
    a, b, c = _runs(bench, first, ["10", None, "0002"])
    d, e = _runs(bench, second, ["2", ""])
    path = f"/resources/backups/database/{uuid}/executions"
    for order, expected in (("size_asc", [d, c, a, e, b]), ("size_desc", [e, b, a, d, c])):
        seen = []
        for number in (1, 2, 3):
            bench.step = f"Read database backup history by {order} on page {number}"
            data = _poll(page, path, sort=order, perPage=2, page=number)
            check((data["sort"], data["currentPage"], data["total"], data["lastPage"]) == (order, number, 5, 3),
                  "Wrong backup sort or page totals")
            seen.extend(r["uuid"] for r in data["rows"])
        check(seen == expected, f"Wrong {order} order for tied, empty or NULL sizes")


def _volume(bench, route, mount):
    bench.step = "Add a persistent volume and its disabled backup schedule"
    bench.api("POST", route + "/storages", 201, {"type": "persistent", "name": name(), "mount_path": mount})
    path = _schedule(bench, route, mount)
    volume = row_id("local_persistent_volumes", path.split("/")[-2])
    backup = sql(rf"""SELECT uuid FROM scheduled_volume_backups WHERE backupable_id={volume}
                  AND backupable_type='App\Models\LocalPersistentVolume'""")
    return path, backup, row_id("scheduled_volume_backups", backup)


def _volume_run(owner, size, status="success"):
    uuid = name()
    sql(f"""INSERT INTO scheduled_volume_backup_executions
        (uuid,scheduled_volume_backup_id,status,size,created_at,updated_at)
        VALUES ({quoted(uuid)},{owner},{quoted(status)},{size},'2026-03-01 00:00:00','2026-03-01 00:00:00')""")
    return uuid


def test_PRSX_59(bench, page):
    """Page tied volume executions across two schedules and exclude a third schedule on another application."""
    host(bench)
    _, app, _, _ = create(bench)
    _, other, _, _ = create(bench)
    first = _volume(bench, "applications/" + app, "/first")[2]
    second = _volume(bench, "applications/" + app, "/second")[2]
    outside = _volume(bench, "applications/" + other, "/first")[2]
    a, b, c = _volume_run(first, 9), _volume_run(second, 9), _volume_run(first, 10)
    _volume_run(outside, 8)
    path = f"/resources/volume-backups/application/{app}/service-executions"
    for number, expected in ((1, [b, a]), (2, [c])):
        bench.step = f"Check the application volume history on page {number}"
        data = _poll(page, path, page=number, perPage=2, sort="size_asc")
        check((data["total"], data["page"], data["lastPage"]) == (3, number, 2), "Wrong volume page count")
        check([r["uuid"] for r in data["executions"]] == expected, "Wrong volume membership or tie order")


def test_PRSX_60(bench, page):
    """Show an in-progress backup on a disabled schedule, keep its count separate and leave the other idle."""
    host(bench)
    _, app, path, _ = create(bench)
    _, uuid, first = _volume(bench, "applications/" + app, "/one")
    _, other, second = _volume(bench, "applications/" + app, "/two")
    _volume_run(first, 400)
    _volume_run(first, 0, "running")
    sql(f"UPDATE scheduled_volume_backups SET created_at='2026-02-01 00:00:00' WHERE id={first}")
    sql(f"UPDATE scheduled_volume_backups SET created_at='2026-02-02 00:00:00' WHERE id={second}")
    bench.step = "Check per-schedule totals and the latest run selected by ID"
    props = _props(bench, page, path + "/backups")
    rows = props["backups"]
    check([(r["uuid"], r["executions"], r["status"]) for r in rows] ==
          [(other, 0, "disabled"), (uuid, 2, "in progress")], "Wrong latest volume run, count or schedule order")
    check(all(r["enabled"] is False and r["saveS3"] is False and r["s3Names"] == [] for r in rows),
          "Wrong schedule booleans or storage selection")
    form = props["create"]
    targets = {option["label"]: option["value"] for option in form["targets"]}
    for row in rows:
        key = targets["Volume: " + row["name"]]
        check(form["existing"][key]["url"] == row["href"], "The volume form links to another schedule")


def test_PRSX_61(bench, page):
    """Select a second network for a configuration link and compare its API identity with the dashboard."""
    server = host(bench)
    project, env = _project(bench)
    path = f"/project/{project}/environment/{env}/configuration"
    bench.step = "Add a second destination to the fixture server"
    network = name()
    dest = bench.api("POST", f"servers/{server}/destinations", 201, dict(name=name(), network=network))["uuid"]
    link = None
    try:
        before = _props(bench, page, path)
        options = [r for r in before["connectServers"] if r["server_uuid"] == server]
        check(len(options) >= 2 and [r["uuid"] for r in options if r["name"].endswith(f" ({network})")] == [dest],
              "Wrong destination choices")
        check(before["link"] is None and all(isinstance(before["connectSources"][key], list)
              for key in ("github_app", "gitlab_app", "gitea_app", "deploy_key")), "Wrong choices before linking")
        bench.step = "Select the second network for manual approval"
        title = bench.api("GET", "projects/" + project)["name"]
        link = bench.api("POST", "config/links", 201, dict(project=title, environment="production", mode="api",
                         server_uuid=server, destination_uuid=dest, auto_apply=False))["uuid"]
        saved = bench.api("GET", "config/links/" + link)
        check(saved["destination_uuid"] == dest and saved["auto_apply"] is False, "Wrong selected network or flag")
        shown = _props(bench, page, path)["link"]
        check(shown["server"]["network"] == network and shown["autoApply"] is False and shown["isGit"] is False,
              "The dashboard did not keep the selected network or approval setting")
    finally:
        if link:
            bench.api("DELETE", "config/links/" + link)
        bench.api("DELETE", "destinations/" + dest)


def test_PRSX_62(bench, page):
    """Keep environment choices in their own project and identify the current destination in resource operations."""
    server = host(bench)
    project, _, path, _ = create(bench)
    other, _ = _project(bench)
    bench.step = "Give the projects separate environments with the same name"
    for parent in (project, other):
        bench.api("POST", f"projects/{parent}/environments", 201, {"name": "staging"})
    expected = {}
    for parent in (project, other):
        expected[row_id("projects", parent)] = [row_id("environments", r["uuid"])
            for r in bench.api("GET", f"projects/{parent}/environments")]
    bench.step = "Read grouped project and server choices"
    props = _props(bench, page, path + "/resource-operations")["sectionProps"]
    actual = {p["id"]: [e["id"] for e in p["environments"]] for p in props["projects"] if p["id"] in expected}
    check(len(actual) == 2 and all(actual[k] == sorted(expected[k]) for k in expected),
          "Wrong or repeated environment under a target project")
    current = props["current"]
    check(current["projectId"] == row_id("projects", project) and current["serverId"] == row_id("servers", server),
          "Wrong current project or server")
    selected = [s for s in props["servers"] if s["id"] == current["serverId"]]
    check(len(selected) == 1 and selected[0]["isFunctional"] is True, "Missing or nonfunctional current server")
    destinations = selected[0]["destinations"]
    check(sum(d["uuid"] == current["destinationUuid"] for d in destinations) == 1, "Wrong current destination")
    check([d["uuid"] for d in destinations] == [r["uuid"] for r in bench.api("GET", f"servers/{server}/destinations")],
          "Resource and server destination lists differ")
