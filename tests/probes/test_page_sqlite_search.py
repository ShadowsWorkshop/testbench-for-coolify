"""Check the rows visible in runner history, shared variables and deployment search."""

from urllib.parse import unquote

from ..bench import check, name
from .test_image_reports import quoted, row_id, sql, timestamp
from .test_page_query_results import _deployments, _history, _props
from .test_servers import _server


def test_PRSX_77(bench, page):
    """Find a completed GitHub Actions job by the lowercase spelling of its workflow name."""
    _, server = _server(bench, 177, server_role="both")
    owner = row_id("servers", server["uuid"])
    check(owner > 0, "Expected a new server")
    bench.step = "Seed a local runner history with two finished jobs and no live GitHub connection"
    source, config, stamp = name(), name(), quoted(timestamp())
    sql(f"""INSERT INTO github_apps (uuid,name,organization,api_url,html_url,team_id,created_at,updated_at)
            SELECT {quoted(source)},'Fixture','fixture','https://example.invalid','https://example.invalid',
                   team_id,{stamp},{stamp} FROM servers WHERE id={owner}""")
    app = row_id("github_apps", source)
    sql(f"""INSERT INTO github_runner_configs (uuid,server_id,github_app_id,labels,is_enabled,created_at,updated_at)
            VALUES ({quoted(config)},{owner},{app},'[]',TRUE,{stamp},{stamp})""")
    parent = row_id("github_runner_configs", config)
    jobs = {name(): "PRÜFUNG", name(): "Freigabe"}
    for number, (uuid, label) in enumerate(jobs.items(), 1):
        sql(f"""INSERT INTO github_runner_executions
                (uuid,server_id,github_app_id,github_runner_config_id,status,conclusion,trigger_workflow_job_id,
                 workflow_name,job_name,repository_full_name,created_at,updated_at,started_at,completed_at)
                VALUES ({quoted(uuid)},{owner},{app},{parent},'completed','success',{number},{quoted(label)},
                        'build','fixture/demo',{stamp},{stamp},{stamp},{stamp})""")

    bench.step = "Check the runner page before filtering its completed jobs"
    path = f"/server/{server['uuid']}/github-runners"
    history = _props(bench, page, path)["executions"]
    check(history is not None, "Runner history is not visible")
    initial = [jobs.get(r["uuid"], "other") for r in history["rows"]]
    check(initial == ["Freigabe", "PRÜFUNG"], f"Initial runner jobs={initial}, expected Freigabe then PRÜFUNG")
    cookies = {c["name"]: c["value"] for c in page.context.cookies([page.url])}
    token = cookies.get("XSRF-TOKEN-HTTP") or cookies.get("XSRF-TOKEN")
    check(token, "No dashboard CSRF cookie")
    headers = {"X-XSRF-TOKEN": unquote(token), "Accept": "application/json", "Referer": page.url}
    for term in ("fung", "prüfung"):
        bench.step = f"Search completed workflows for {term}"
        reply = page.request.fetch(path + "/executions", method="POST", headers=headers, max_redirects=0,
                                   data=dict(search=term, status="completed", page=1, perPage=25))
        check(reply.status == 200, f"Runner search HTTP {reply.status}")
        result = reply.json()["executions"]
        found = [jobs.get(row["uuid"], "other") for row in result["rows"]]
        check(result["total"] == 1 and found == ["PRÜFUNG"],
              f"Runner search {term} total={result['total']} rows={found}, expected 1 ['PRÜFUNG']")


def test_PRSX_78(bench, page):
    """Show äcker before Äpfel on both Shared Variables pages when sorting projects by lowercase name."""
    bench.step = "Create projects that sort in reverse order if only ASCII letters are folded"
    prefix = name()
    labels = {}
    for label in ("Äpfel", "äcker"):
        uuid = bench.api("POST", "projects", 201, {"name": prefix + "-" + label})["uuid"]
        labels[uuid] = label
    orders = {}
    for group in ("projects", "environments"):
        bench.step = "Read the project order in shared variables for " + group
        props = _props(bench, page, "/shared-variables/" + group)
        orders[group] = [labels[p["uuid"]] for p in props["projects"] if p["uuid"] in labels]
    check(all(order == ["äcker", "Äpfel"] for order in orders.values()),
          f"Shared variables {orders}, expected ['äcker', 'Äpfel'] on both pages")


def _releases(bench):
    app, _, project, _, ids = _deployments(bench)
    bench.step = "Give two finished deployments commit messages with dotted and plain capital I"
    messages = {ids[0]: "İstanbul", ids[1]: "Istanbul"}
    for uuid, city in messages.items():
        sql(f"""UPDATE application_deployment_queues SET commit_message={quoted(city + ' release')}
                WHERE deployment_uuid={quoted(uuid)}""")
    return app, project, messages


def _check_results(group, collection, messages, term):
    found = [messages.get(r["uuid"], "other") for r in group[collection]]
    check(group["total"] == 2 and found == ["Istanbul", "İstanbul"],
          f"Search {term} total={group['total']} rows={found}, expected 2 ['Istanbul', 'İstanbul']")


def test_PRSX_79(bench, page):
    """Find both İstanbul and Istanbul release commits on the team deployments page."""
    _, project, messages = _releases(bench)
    for term in ("stanbul release", "istanbul release"):
        bench.step = "Search team deployments for " + term
        group = _props(bench, page, "/deployments", project=project, search=term)["deployments"]
        _check_results(group, "data", messages, term)


def test_PRSX_80(bench, page):
    """Find both İstanbul and Istanbul release commits in the application deployment history."""
    app, _, messages = _releases(bench)
    for term in ("stanbul release", "istanbul release"):
        bench.step = "Search application deployment history for " + term
        _check_results(_history(page, app, search=term, sort="newest"), "rows", messages, term)
