"""Keep the original resource identifiers and compare every page of both histories."""
from migration.seed import CHANNELS
from migration.workloads import http_state, state
from tests.bench import check


def routes(data):
    for path in """health version team team/members teams teams/current teams/current/members teams/0
                   teams/0/members settings/email team/envs projects applications databases services servers
                   resources tags destinations github-apps gitlab-apps gitea-apps security/keys s3-storages
                   cloud-init-scripts deployments""".split():
        yield path, path
    for channel in CHANNELS:
        yield "notifications/" + channel, "notifications/" + channel
    yield from data.details.items()
    for group, key in (("cloud-init-scripts", "script"), ("s3-storages", "s3")):
        if uuid := getattr(data, key, None):
            yield group + "/item", group + "/" + uuid
    for label, project, environment in (("primary", data.project, data.production),
                                        ("linked", data.other, data.other_env)):
        base = "projects/" + project
        for suffix in ("", "/environments", "/envs"):
            yield label + " project" + suffix, base + suffix
        yield label + " environment", base + "/" + environment
        yield label + " environment/envs", base + "/environments/" + environment + "/envs"
        yield label + " environment/config", "environments/" + environment + "/config/export"
    if data.environment:
        yield "second environment", f"projects/{data.project}/{data.environment}"
    if data.link:
        yield "config/link", "config/links/" + data.link
        yield "config/link/revisions", "config/links/" + data.link + "/revisions"
    server = "servers/" + data.server
    yield "server", server
    for item in """resources domains envs destinations proxy registries sentinel log-drains docker-cleanup
                   docker-cleanup/executions image-scanning cloudflare-tunnel""".split():
        yield "server/" + item, server + "/" + item
    for label, route in data.routes.items():
        yield label, route
        if not route.startswith("services/"):
            yield label + "/logs", route + "/logs?lines=5"
        children = {
            "applications": "envs storages tags scheduled-tasks destinations previews rollback-images config/export",
            "databases": "envs storages tags backups",
            "services": "envs storages tags scheduled-tasks applications databases",
        }
        for suffix in children[route.split("/")[0]].split():
            yield label + "/" + suffix, route + "/" + suffix
        for index, uuid in enumerate(data.deployments.get(label, []), 1):
            yield f"{label}/deployment[{index}]", "deployments/" + uuid
    if data.task:
        yield "task/executions", data.task + "/executions"
    if data.schedule:
        yield "backup/executions", data.schedule + "/executions"


def get(bench, path):
    reply = bench.http.get(path)
    try:
        body = reply.json()
    except ValueError:
        body = reply.text
    return reply.status_code, body


def pages(bench, route, audit=False):
    rows = []
    for page in range(1, 21):
        reply = bench.api("GET", f"{route}?per_page=100&page={page}")
        chunk = reply if isinstance(reply, list) else reply["data" if audit else "deployments"]
        rows.extend(chunk or [])
        if len(chunk or []) < 100:
            if not audit:
                check(len(rows) == reply["count"], "Wrong deployment total")
                check(len({r["deployment_uuid"] for r in rows}) == len(rows), "Duplicate history rows")
            return rows
    raise ValueError("History exceeded fixture size")


def snapshot(bench, data, report):
    saved = {}
    count = 0
    for label, path in routes(data):
        result = report.run("GET " + label, get, bench, path)
        if result:
            status, body = result
            if status != 200:
                report.fail(f"GET {label} HTTP {status}")
            saved["status " + label] = status
            saved["GET " + label] = body
            count += 1
    saved["GET audit-events"] = report.run("audit history", pages, bench, "audit-events", True)
    total = 0
    for label, route in data.routes.items():
        if route.startswith("applications/"):
            rows = report.run(label + " history", pages, bench, "deployments/" + route)
            saved["GET " + label + "/history"] = rows
            total += len(rows or [])
    if total <= 1000:
        report.fail("fewer than 1001 deployments")
    report.line(f"read {count} endpoints and {total} deployment records")
    saved.update(report.run("container state", state, data) or {})
    http = report.run("application replies", http_state, data) or {}
    for label, reply in http.items():
        if not reply or reply["status"] >= 400:
            report.fail(label + " did not answer successfully")
    saved.update(http)
    return saved
