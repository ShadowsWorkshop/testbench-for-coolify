"""Compare the same ordered dashboard and API projections on both databases."""

import json
import re
from urllib.parse import urlencode

import pytest

from ..bench import check, name
from ..deployment import create
from ..running import host
from .test_image_reports import quoted, row_id, sql, timestamp


def _props(bench, browser_page, path, **filters):
    reply = browser_page.request.get(path + "?" + urlencode(filters), max_redirects=0)
    check(reply.status == 200, f"Dashboard HTTP {reply.status}")
    # Read the initial page payload. Do not depend on browser rendering time.
    match = re.search(r'<script[^>]*data-page="app"[^>]*>(.*?)</script>', reply.text(), re.S)
    if not match and bench.php:
        bench.step = "PHP uses a different dashboard page format"
        pytest.skip(bench.step)
    check(match, "Missing dashboard page data")
    return json.loads(match[1])["props"]


def _server_counts(bench, page, server):
    servers = _props(bench, page, "/servers")["servers"]
    rows = [s["resourceCount"] for s in servers if s["uuid"] == server]
    check(len(rows) == 1 and type(rows[0]) is int, "Expected one server with a numeric count")
    return rows[0]


def test_PRSX_13(bench, page):
    """Count two resources once per server and show one distinct server on the projects page."""
    server = host(bench)
    bench.step = "Check the listed and selected server"
    items = bench.api("GET", "servers")
    selected = bench.api("GET", f"servers/{server}")
    check([s["name"] for s in items if s["uuid"] == server] == [selected["name"]], "Wrong server row")
    check(selected["settings"]["is_usable"] is True, "Server usable flag is not true")
    before = _server_counts(bench, page, server)
    project, _, _, _ = create(bench)
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.api("POST", "databases/postgresql", 201, dict(name=name(), project_uuid=project,
              server_uuid=server, environment_uuid=env, image="postgres:15.15-alpine"))
    bench.step = "Compare counts and distinct server names in projects and servers"
    projects = _props(bench, page, "/projects")["projects"]
    actual = [(p["resourceCount"], p["environmentCount"], p["serverNames"]) for p in projects if p["uuid"] == project]
    check(actual == [(2, 1, [selected["name"]])], "Wrong resource count or repeated server name")
    check(_server_counts(bench, page, server) == before + 2, "Server count did not increase by two")


def _deployments(bench):
    server = row_id("servers", host(bench))
    project, app, _, _ = create(bench)
    parent = row_id("applications", app)
    key = name()
    ids = [name().replace("7", "a") for _ in range(13)]
    stamp = quoted(timestamp(-1))
    bench.step = "Prepare tied deployment times with mixed statuses, messages and sources"
    values = []
    for i, uuid in enumerate(ids):
        message = quoted(key.upper() if i % 2 else key)
        status = "failed" if i == 12 else "finished"
        gate = quoted(json.dumps({"blocked": i == 11}))
        values.append(f"('{parent}',{quoted(uuid)},{server},'localhost','fixture',{message},'{status}',"
                      f"{stamp},{stamp},{stamp},{gate},{37 if i == 1 else 0},{'TRUE' if i == 2 else 'FALSE'})")
    sql("""INSERT INTO application_deployment_queues
        (application_id,deployment_uuid,server_id,server_name,application_name,commit_message,status,
         created_at,updated_at,finished_at,scan_gate_result,pull_request_id,is_webhook) VALUES """ + ",".join(values))
    return app, server, row_id("projects", project), key, ids


def test_PRSX_14(bench, page):
    """Filter all deployments by mixed case, project, server and status and check both page boundaries."""
    _, server, project, key, ids = _deployments(bench)
    bench.step = "Read deployment pages with all filters and a JSON gate flag"
    for number, expected in ((1, ids[2:12][::-1]), (2, ids[:2][::-1]), (3, [])):
        group = _props(bench, page, "/deployments", search=key, status="finished", server=server,
                       project=project, perPage=10, page=number)["deployments"]
        rows = group["data"]
        check((group["total"], group["lastPage"]) == (12, 2), f"Wrong filtered total on page {number}")
        check([r["uuid"] for r in rows] == expected, f"Wrong deployment order on page {number}")
        check(all(r["spinning"] is False and r["status"] == ("Blocked" if r["uuid"] == ids[11] else "Success")
                  for r in rows), "Wrong deployment gate label or boolean")


def _history(page, app, **params):
    path = f"/resources/deployments/{app}?" + urlencode(params, doseq=True)
    reply = page.request.get(path, headers={"Accept": "application/json"}, max_redirects=0)
    check(reply.status == 200, f"History HTTP {reply.status}")
    return reply.json()


def test_PRSX_15(bench, page):
    """Search deployment history with array filters, oldest first and a nonzero offset."""
    app, server, _, key, ids = _deployments(bench)
    bench.step = "Read filtered application history with tied timestamps"
    group = _history(page, app, search=key.upper(), sort="oldest", skip=2, take=4,
                     **{"filters[]": ["status:finished", f"server:{server}"]})
    check(group["total"] == 12, "Wrong deployment history total")
    check([r["uuid"] for r in group["rows"]] == ids[2:6], "Wrong deployment history page or order")
    check(group["rows"][0]["sourceKey"] == "webhook", "Wrong webhook boolean in history")


def test_PRSX_16(bench, page):
    """Find one pull request by numeric text and by the pull request selector."""
    app, _, _, _, ids = _deployments(bench)
    bench.step = "Compare numeric history search with the pull request selector"
    # A random deployment UUID can also contain digits. The generated IDs exclude the digit seven.
    number = 731942108
    sql(f"UPDATE application_deployment_queues SET pull_request_id={number} WHERE deployment_uuid={quoted(ids[1])}")
    for params in (dict(search=str(number)), dict(pull_request_id=number)):
        group = _history(page, app, **params)
        check(group["total"] == 1 and [r["uuid"] for r in group["rows"]] == ids[1:2], "Wrong numeric match")


def _events(bench):
    bench.step = "Prepare event rows with tied dates, NULL actors, case variants and structured metadata"
    tag = name()
    rows = []
    for i, actor in enumerate(("Beta", None, "Alpha", "Alpha", "Delta", "Gamma", "Zeta")):
        description = tag + ("Mix" if i != 4 else "MIX") + str(i)
        source = "ui" if i == 5 else "api"
        action = "deleted" if i == 6 else "updated"
        metadata = quoted(json.dumps({"item": {"index": i, "selected": i == 3}}))
        rows.append(f"(0,'fixture.updated','{source}','{action}','user',{quoted(actor) if actor else 'NULL'},"
                    f"{quoted(description)},{metadata},'2026-10-25 01:30:00')")
    sql("""INSERT INTO audit_events (team_id,event,source,action,actor_type,actor_name,description,metadata,created_at)
        VALUES """ + ",".join(rows))
    return tag + "Mix"


def _event_page(bench, key, page):
    reply = bench.http.get("audit-events", params=dict(search=key, source="api", action="updated",
                                                      per_page=2, page=page))
    check(reply.status_code == 200, f"Audit HTTP {reply.status_code}")
    check(reply.headers.get("X-Total-Count") == "4", f"Expected 4 case-sensitive events, total {reply.headers.get('X-Total-Count')}")
    return reply.json()


def test_PRSX_17(bench):
    """Keep case-sensitive event search, source and action filters and stable time order."""
    key = _events(bench)
    bench.step = "Read two audit API pages and one empty page"
    for page, indices in enumerate(([3, 2], [1, 0], []), start=1):
        rows = _event_page(bench, key, page)
        check([r["description"] for r in rows] == [key + str(i) for i in indices], "Wrong audit page or case match")


def test_PRSX_18(bench):
    """Preserve nested JSON booleans and UTC timestamps in the audit API."""
    key = _events(bench)
    bench.step = "Read audit metadata and the UTC timestamp at a daylight saving boundary"
    rows = bench.api("GET", "audit-events?search=" + key + "3")
    check(len(rows) == 1, "Missing exact audit row")
    item = (rows[0].get("metadata") or {}).get("item", {})
    check(item.get("index") == 3 and item.get("selected") is True, "Wrong nested JSON number or boolean")
    check(rows[0]["created_at"] == "2026-10-25T01:30:00.000000Z", "Wrong UTC timestamp")


def test_PRSX_19(bench, page):
    """Sort audit actors with NULL last ascending and first descending, then break ties by ID."""
    key = _events(bench)
    bench.step = "Compare dashboard actor order and case with the audit event fixture"
    for direction, indices in (("asc", [3, 2, 0, 1]), ("desc", [1, 0, 3, 2])):
        group = _props(bench, page, "/team/audit-log", search=key, source="api", action="updated",
                       sort="actor-" + direction)["events"]
        check(group["total"] == 4, f"Wrong actor filter count {group['total']}")
        check([r["description"] for r in group["data"]] == [key + str(i) for i in indices],
              f"Wrong NULL or tie order for {direction} actors")
