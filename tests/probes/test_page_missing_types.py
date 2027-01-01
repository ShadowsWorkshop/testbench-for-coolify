"""Check that the two newest standalone database types appear in resource lists."""

from urllib.parse import urlencode, urlsplit

from ..bench import check, name
from ..running import host
from .test_mcp import _start, _tool


def _databases(bench):
    if not hasattr(bench, "missing_types_fixture"):
        server = host(bench)
        project = bench.project()
        environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
        prefix = name()
        fixture = {}
        bench.step = "Create a stopped InfluxDB database and a stopped SQLite database"
        for kind, fields in (
            ("influxdb", {"image": "influxdb:2.9-alpine"}),
            ("sqlite", {"image": "peakimages/sqlite:3.55.0-v0.4.0", "sqlite_databases": "app.db"}),
        ):
            title = f"{prefix}-{kind}"
            uuid = bench.api("POST", "databases/" + kind, 201, fields | {
                "name": title, "project_uuid": project, "environment_uuid": environment,
                "server_uuid": server, "instant_deploy": False,
            })["uuid"]
            fixture[kind] = (uuid, title)
        bench.missing_types_fixture = project, environment, prefix, fixture
    return bench.missing_types_fixture


def _page_json(page, path):
    reply = page.request.get(path, max_redirects=0)
    check(reply.status == 200, f"Expected dashboard HTTP 200, got {reply.status}")
    return reply.json()


def _counts(rows, fixture, key="uuid"):
    return {kind: sum(row.get(key) == (title if key == "name" else uuid) for row in rows)
            for kind, (uuid, title) in fixture.items()}


def _one_each(counts):
    check(counts == {"influxdb": 1, "sqlite": 1}, f"Expected one row for each database type, got {counts}")


def test_PRSX_88(bench):
    """List both databases in the API details of their environment."""
    project, environment, _, fixture = _databases(bench)
    bench.step = "Check that the general resource list includes both fixtures"
    _one_each(_counts(bench.api("GET", "resources"), fixture))
    bench.step = "Check the database rows in the environment details"
    detail = bench.api("GET", f"projects/{project}/{environment}")
    rows = [row for group in detail.values() if isinstance(group, list)
            for row in group if isinstance(row, dict)]
    _one_each(_counts(rows, fixture))


def test_PRSX_89(bench):
    """Keep both configured databases in the environment export."""
    _, environment, _, fixture = _databases(bench)
    bench.step = "Export the environment and match the entries to the source databases"
    document = bench.api("GET", f"environments/{environment}/config/export")
    entries = document["resources"]
    imports = [row for item in document["environments"].values() for row in item.get("import", [])]
    counts = {kind: sum(row["uuid"] == uuid and entries.get(row["to"], {}).get("type") == kind
                        for row in imports) for kind, (uuid, _) in fixture.items()}
    _one_each(counts)


def test_PRSX_90(bench, page):
    """Show both databases as attached resources of the same tag."""
    _, _, _, fixture = _databases(bench)
    tag = name()
    bench.step = "Attach one tag to both databases"
    for uuid, _ in fixture.values():
        bench.api("POST", f"databases/{uuid}/tags", 201, {"tag_name": tag})
    bench.step = "Read the tag page resource picker"
    groups = _page_json(page, f"/tags/{tag}/resources")["groups"]
    tagged = [row for group in groups for row in group["resources"] if row.get("tagged") is True]
    _one_each(_counts(tagged, fixture))


def test_PRMX_01(bench, page):
    """Find one correctly linked entry for each database in global search."""
    project, environment, _, fixture = _databases(bench)
    bench.step = "Read the global search entries for both databases"
    rows = _page_json(page, "/shell/search")["searchable"]
    counts = {}
    for kind, (uuid, title) in fixture.items():
        expected = f"/project/{project}/environment/{environment}/database/{uuid}"
        counts[kind] = sum(row.get("name") == title and row.get("subtype") == kind
                           and urlsplit(row.get("link") or "").path == expected for row in rows)
    _one_each(counts)


def test_PRMX_02(bench, page):
    """Count each database and its saved schedule on the Backups page."""
    _, _, prefix, fixture = _databases(bench)
    bench.step = "Save one disabled backup schedule for each database"
    for uuid, _ in fixture.values():
        bench.api("POST", f"databases/{uuid}/backups", 201, {"frequency": "0 3 * * *", "enabled": False})
    bench.step = "Read the filtered Backups overview"
    rows = _page_json(page, "/dashboard/backups/data?" + urlencode({"search": prefix}))["rows"]
    _one_each(_counts(rows, fixture, "name"))
    for kind, (_, title) in fixture.items():
        row = next(row for row in rows if row["name"] == title)
        counts = row["schedules"], row["enabledSchedules"]
        check(counts == (1, 0), f"{kind} expected schedule counts (total, enabled) (1, 0), got {counts}")


def test_PRMX_03(bench):
    """Count both database types in the MCP infrastructure overview."""
    project, _, _, _ = _databases(bench)
    _start(bench)
    summary = _tool(bench, "get_infrastructure_overview", {})["data"]
    rows = [row for row in summary["projects"] if row["uuid"] == project]
    check(len(rows) == 1, f"Expected one fixture project in the MCP overview, got {len(rows)}")
    count = rows[0]["counts"]["databases"]
    check(count == 2, f"Expected two databases in the MCP project total, got {count}")
