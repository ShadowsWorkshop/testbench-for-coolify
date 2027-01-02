"""Check terminal targets and server metrics after their inputs change."""

import re
import time
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit

import pytest

from ..bench import check, docker, name, open_screen, wait
from ..running import IMAGE, host
from .test_image_reports import fixture_registry, row_id, sql
from .test_page_team_roles import dismiss_release


@pytest.fixture
def page_errors(bench, page):
    errors = []

    def record(error):
        match = re.search(r"svelte\.dev/e/([a-z_]+)", str(error)) if not bench.php else None
        errors.append(match.group(1) if match else "unclassified")

    page.on("pageerror", record)
    try:
        yield
    finally:
        page.remove_listener("pageerror", record)
        check(not errors, "Page errors: " + ", ".join(errors))


@contextmanager
def enabled_server_setting(server, setting):
    server_id = row_id("servers", server)
    previous = sql(f"SELECT CASE WHEN {setting} THEN 1 ELSE 0 END "
                   f"FROM server_settings WHERE server_id = {server_id}")
    check(previous in ("0", "1"), "The fixture server has no settings row")
    sql(f"UPDATE server_settings SET {setting} = TRUE WHERE server_id = {server_id}")
    try:
        yield
    finally:
        value = "TRUE" if previous == "1" else "FALSE"
        sql(f"UPDATE server_settings SET {setting} = {value} WHERE server_id = {server_id}")


def test_PRFP_95(bench, page, page_errors):
    """Remove a stopped container from the open terminal target picker."""
    server = host(bench)
    fixture_registry(bench)
    dismiss_release(bench, page)
    target = name() + ".shell_test"
    with enabled_server_setting(server, "is_terminal_enabled"):
        docker("run", "-d", "--name", target, "--entrypoint", "/bin/sh", IMAGE, "-c", "sleep 100")
        try:
            bench.step = "Show the running fixture container in the terminal picker"
            open_screen(page, "/terminal")
            search = page.get_by_label("Filter terminal targets").filter(visible=True)
            search.wait_for(timeout=10000)
            search.fill(target, timeout=3000)
            choice = page.get_by_role("button", name=re.compile(re.escape(target))).filter(visible=True)
            choice.wait_for(timeout=6000)

            bench.step = "Stop the container while the picker stays open and search again"
            docker("stop", "-t", "1", target)
            check(docker("inspect", "-f", "{{.State.Running}}", target).strip() == "false",
                  "Docker still reports the fixture container running")
            search.fill("", timeout=3000)
            search.fill(target, timeout=3000)
            page.wait_for_timeout(6000)
            still_offered = choice.count() > 0

            bench.step = "Verify the stopped container is absent after reopening the terminal"
            open_screen(page, "/terminal")
            search.wait_for(timeout=10000)
            search.fill(target, timeout=3000)
            page.wait_for_timeout(500)
            check(choice.count() == 0, "The terminal picker still offers the stopped container after reload")
            check(not still_offered, "The open picker still offered the stopped container. Reload removed it.")
        finally:
            docker("rm", "-f", target)


def test_PRFP_96(bench, page, page_errors):
    """Keep the latest server metrics range when an older request finishes last."""
    if bench.php:
        pytest.skip("PHP loads server metrics through Livewire and has no independent metrics JSON route to delay")
    server = host(bench)
    dismiss_release(bench, page)
    pattern = "**/servers/metrics-data/*"
    held = []
    settling = {"late": False}
    now = int(time.time() * 1000)

    def metrics_data(route):
        interval = parse_qs(urlsplit(route.request.url).query).get("interval", [""])[0]
        if interval == "5" and not settling["late"]:
            held.append(route)
            return
        points = [[now - 60000, 41], [now, 42]] if interval == "720" else []
        route.fulfill(json={"cpuSeries": points, "memorySeries": [], "diskSeries": [],
                            "loadSeries": [], "networkRxSeries": [], "networkTxSeries": []})

    with enabled_server_setting(server, "is_metrics_enabled"):
        page.route(pattern, metrics_data)
        try:
            bench.step = "Open server metrics and delay the initial five-minute response"
            open_screen(page, f"/server/{server}/metrics")
            time_range = page.get_by_label("Time range", exact=True)
            time_range.wait_for(timeout=10000)

            def requested():
                page.wait_for_timeout(100)
                return bool(held)

            wait(requested, "the pending five-minute metrics request", 6)

            bench.step = "Select Last 12 hours and verify its CPU sample appears"
            time_range.click(timeout=3000)
            page.get_by_role("option", name="Last 12 hours", exact=True).click(timeout=3000)
            cpu = page.locator('[data-settings-section-title="CPU usage"]')
            sample = cpu.get_by_text(re.compile(r"^42(?:\.0+)?%$"))
            sample.wait_for(timeout=8000)

            bench.step = "Finish the old request and compare the selected range with the CPU chart"
            settling["late"] = True
            for pending in held:
                metrics_data(pending)
            held.clear()
            page.wait_for_timeout(1500)
            check("Last 12 hours" in time_range.inner_text(timeout=3000),
                  "The selected range changed when the older response arrived")
            check(sample.is_visible(),
                  "Last 12 hours stayed selected, but the late five-minute response removed its CPU sample")
        finally:
            for pending in held:
                pending.abort()
            page.unroute(pattern, metrics_data)
