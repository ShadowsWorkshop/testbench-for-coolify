"""Read the actual dashboard and compare only the synthetic fixtures."""

from ..bench import check, docker, name, open_screen, wait
from ..deployment import create
from ..running import host, redeploy
from .test_image_reports import quoted, row_id, run, sql
from .test_import_restore import _backup, _db
from .test_page_query_results import _deployments, _history, _props


def test_PRSX_31(bench, page):
    """Match mixed-case umlauts and one emoji in deployment history without matching two characters."""
    app, _, _, _, ids = _deployments(bench)
    bench.step = "Compare case-insensitive deployment history search and escaped wildcards"
    for uuid, word in zip(ids, ["MÄRZ🦦x", "März🐈x", "märz🐈🐈x", "März_x", "märz%x", "märz\\x"]):
        sql(f"UPDATE application_deployment_queues SET commit_message={quoted(word)} WHERE deployment_uuid={quoted(uuid)}")
    for pattern, indices, label in (("märz_x", [0, 1, 3, 4, 5], "single character"),
                                    (r"März\_x", [3], "escaped underscore"),
                                    (r"März\%x", [4], "escaped percent"),
                                    (r"März\\x", [5], "escaped slash")):
        result = _history(page, app, search=pattern, sort="oldest")
        actual = [r["uuid"] for r in result["rows"]]
        check(result["total"] == len(indices) and actual == [ids[i] for i in indices],
              f"{label} expected {len(indices)} rows, got {len(actual)}")


def test_PRSX_32(bench, page):
    """Combine repeated status and source filters, skip duplicates and order by newest ID on a tie."""
    app, server, _, _, ids = _deployments(bench)
    bench.step = "Read repeated status, source and numeric server filters"
    filters = ["status:finished", "status:failed", "status:finished", "source:webhook", "source:pull-request",
               f"server:{server}"]
    result = _history(page, app, **{"filters[]": filters})
    check(result["total"] == 2, f"Expected two filtered deployments, got {result['total']}")
    check([(r["uuid"], r["sourceKey"]) for r in result["rows"]] == [(ids[2], "webhook"), (ids[1], "pull-request")],
          "Wrong source, boolean precedence or tie order")


def test_PRSX_33(bench, page):
    """Sort a mixed application and database resource switcher with exactly one active item."""
    server = host(bench)
    project, app, _, _ = create(bench)
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Name a pair of resources in reverse order"
    bench.api("PATCH", "applications/" + app, 200, {"name": "zulu-" + name()})
    db = bench.api("POST", "databases/postgresql", 201, dict(project_uuid=project, environment_uuid=env,
                   server_uuid=server, image="postgres:15.15-alpine", name="alpha-" + name()))["uuid"]
    bench.step = "Compare the resource selectors on both dashboard pages"
    for kind, selected, suffix in (("application", app, "/advanced"), ("database", db, "")):
        url = f"/project/{project}/environment/{env}/{kind}/{selected}{suffix}"
        props = _props(bench, page, url)
        groups = props["breadcrumbs"]["switchers"]
        rows = next(g["items"] for g in groups if g["title"] == "Resources")
        check([r["uuid"] for r in rows] == [db, app], f"Wrong {kind} switcher order or membership")
        check(all(r["active"] is (r["uuid"] == selected) for r in rows), "Wrong active resource")


def test_PRSX_34(bench, page):
    """Check queue names, integer counts and delayed job order on the workers page and API."""
    host(bench)
    bench.step = "Compare the workers API and the dashboard queue projection"
    api = bench.api("GET", "workers")
    dashboard = _props(bench, page, "/settings/workers")["workers"]
    names = [q["name"] for q in api["queues"]]
    check(names and len(set(names)) == len(names) and names[0] == "inbox", "Wrong queue names")
    check([q["name"] for q in dashboard["queues"]] == names, "Worker API and page queue order differ")
    for data in (api, dashboard):
        check(all(type(q[k]) is int and q[k] >= 0 for q in data["queues"] for k in ("waiting", "delayed", "running")),
              "Queue counts must be nonnegative integers")
        times = [r["available_at"] for r in data["delayed_jobs"]]
        check(times == sorted(times), "Delayed jobs are out of order")
        check(any(n["state"] == "running" for n in data["nodes"]), "Missing running worker")


def test_PRSX_35(bench, page):
    """Download a real PostgreSQL backup and match the byte count on the disposable server."""
    route, _ = _db(bench, "postgresql", "postgres:15.15-alpine")
    filename = _backup(bench, route)
    execution = row_id("scheduled_database_backup_executions", filename, "filename")
    bench.step = "Compare the database backup attachment with its server file"
    size = int(run("sudo", "-n", "stat", "-c", "%s", "--", filename))
    reply = page.request.get(f"/download/backup/{execution}", max_redirects=0, timeout=30000)
    check(reply.status == 200, f"Backup HTTP {reply.status}")
    check(reply.headers.get("content-disposition", "").startswith("attachment"), "Missing backup attachment")
    check(size > 0 and len(reply.body()) == size, "Downloaded backup has the wrong size")


def test_PRSX_36(bench, page):
    """Refresh a running application after its fixture container stops and verify the saved state."""
    host(bench)
    _, app, path, _ = create(bench)
    route = "applications/" + app
    container = redeploy(bench, route)
    bench.step = "Wait for the application status on the dashboard"
    open_screen(page, path + "/advanced")
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running fixture status", 40)
    bench.step = "Stop the fixture and observe the dashboard status refresh"
    with page.expect_response(lambda r: r.request.method == "POST" and
                              f"/resources/layout/application/{app}/check" in r.url, timeout=30000) as polled:
        docker("stop", container["Id"])
    check(polled.value.status == 200, f"Resource refresh HTTP {polled.value.status}")
    wait(lambda: bench.api("GET", route)["status"].startswith("exited"), "exited fixture status", 45)
    saved = sql(f"SELECT status FROM applications WHERE uuid={quoted(app)}")
    check(saved.startswith("exited"), "The server poll did not save the exited status")
