"""Check server resource counts, log drain validation and metrics dates."""

from datetime import datetime, timedelta, timezone

from ..bench import check, name, open_screen, token, wait
from .test_page_forms import shown
from .test_servers import _server


def _resource_count(page, server):
    open_screen(page, "/servers")
    row = page.locator(f'a[href$="/server/{server}"]')
    count = row.locator('[title$=" resource"], [title$=" resources"]').filter(visible=True)
    label = shown(count, "the server resource count").get_attribute("title")
    return int(label.split()[0])


def test_PRSX_85(bench, page):
    """Count a stopped InfluxDB database until it is deleted."""
    server = next(row["uuid"] for row in bench.api("GET", "servers") if row["name"] == "localhost")
    resources = f"servers/{server}/resources"
    bench.step = "Read the starting server resource count"
    before = _resource_count(page, server)

    project = bench.project()
    bench.step = "Create a stopped InfluxDB database"
    uuid = bench.api("POST", "databases/influxdb", 201, {
        "name": name(), "project_uuid": project, "environment_name": "production",
        "server_uuid": server, "image": "influxdb:2.9-alpine", "instant_deploy": False,
    })["uuid"]
    try:
        bench.step = "Read the resource list and count with the stopped database"
        present = sum(row["uuid"] == uuid for row in bench.api("GET", resources))
        after_add = _resource_count(page, server)
    finally:
        bench.step = "Delete the stopped fixture database"
        bench.api("DELETE", "databases/" + uuid, 200, {"docker_cleanup": False})

    bench.step = "Check the resource list and count after deletion"
    wait(lambda: all(row["uuid"] != uuid for row in bench.api("GET", resources)),
         "the database to leave the server resource list", 30)
    after_delete = _resource_count(page, server)
    check(present == 1, f"Expected one InfluxDB row while configured, got {present}")
    counts = before, after_add, after_delete
    check(counts == (before, before + 1, before),
          f"Expected counts before, after creation and after deletion {(before, before + 1, before)}, got {counts}")


def test_PRSX_86(bench):
    """Explain why a custom log drain cannot use the wrong input port."""
    server, saved = _server(bench, 86, ip="127.0.0.2", port=1)
    check(not saved["settings"]["is_reachable"], "Expected an unvalidated fixture server")
    route = server + "/log-drains"
    bearer = token("deploy")
    bench.step = "Enable a custom log drain with a forward input on port 24225"
    errors = bench.api("PATCH", route, 422, {
        "is_logdrain_custom_enabled": True,
        "logdrain_custom_config": "[INPUT]\n    Name forward\n    Port 24225\n"
                                  "[OUTPUT]\n    Name stdout\n    Match *\n",
    }, bearer=bearer).get("errors", {})
    reasons = errors.get("logdrain_custom_config", [])
    check(any("24224" in reason for reason in reasons),
          f"Expected the port 24224 requirement in the configuration error, got {len(reasons)} field errors")
    enabled = bench.api("GET", route)["is_logdrain_custom_enabled"]
    check(enabled is False, f"Expected the rejected log drain to stay off, got enabled={enabled}")


def test_PRSX_87(bench):
    """Accept the same metrics dates with either ISO time zone offset."""
    server, _ = _server(bench, 87, ip="127.0.0.3", port=1)
    end = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
    start = end - timedelta(minutes=5)
    bench.step = "Read the same server metrics window with two UTC offset formats"
    for label, date_format in (("with a colon", None), ("without a colon", "%Y-%m-%dT%H:%M:%S%z")):
        dates = [value.strftime(date_format) if date_format else value.isoformat() for value in (start, end)]
        reply = bench.http.get(server + "/metrics", params={"from": dates[0], "to": dates[1], "types": "cpu"})
        check(reply.status_code == 200, f"Expected HTTP 200 for UTC offset {label}, got {reply.status_code}")
        check("cpu" in reply.json(), f"The CPU result is missing for UTC offset {label}")
