"""Check that dashboard controls read the values saved by their handlers."""
import os
import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import CheckFailed, check, wait
from ..deployment import create
from ..running import host
from .test_page_forms import field, settle, visit
from .test_page_settings import button, save_bar
from .test_service_edits import _part
from .test_variables_scope import _location, _service, _service_start


def _timestamps(page, expected=None):
    # The visible check mark is part of the accessible name in the PHP menu.
    control = page.get_by_role("menuitemcheckbox", name=re.compile(r"^Timestamps(?:\s*✓)?$"))
    ready = control if expected is None else control.and_(page.locator(f'[aria-checked="{expected}"]'))
    trigger = page.get_by_role("button", name="View", exact=True)
    for _ in range(5):
        try:
            if not control.is_visible() and trigger.get_attribute("aria-expanded", timeout=3000) != "true":
                trigger.click(timeout=3000)
            ready.wait_for(state="visible", timeout=3000)
            state = ready.get_attribute("aria-checked", timeout=3000)
            if state in ("true", "false"):
                return control, state
        except BrowserTimeout:
            continue
    raise CheckFailed("The Timestamps control did not show the selected state" if expected is not None
                      else "The View menu did not show the Timestamps control")


def _service_logs(bench, *parts):
    where, _ = _location(bench)
    route = _service(bench, where, *parts)
    _service_start(bench, route, parts)
    service = route.split("/")[1]
    path = f"/project/{where['project_uuid']}/environment/{where['environment_uuid']}/service/{service}/logs"
    return service, path


def _toggle_timestamps(bench, page, service):
    control, before = _timestamps(page)
    expected = "true" if before == "false" else "false"

    def saved(response):
        if response.request.method != "POST":
            return False
        url = urlsplit(response.url).path
        if bench.php:
            return "/livewire/" in url and "toggleTimestamps" in (response.request.post_data or "")
        return url.endswith(f"/service/{service}/timestamps")

    bench.step = "Save the Timestamps choice for the running service part"
    try:
        with page.expect_response(saved, timeout=10000) as pending:
            control.click(timeout=5000)
    except BrowserTimeout:
        raise CheckFailed("The Timestamps control did not complete a save request") from None
    response = pending.value
    check(response.ok, f"The Timestamps save returned HTTP {response.status}")
    if not bench.php:
        check(response.json().get("timestamps") is (expected == "true"),
              "The Timestamps save did not acknowledge the selected state")
    _timestamps(page, expected)
    return expected


def test_PRPF_48(bench, page):
    """Keep the Timestamps choice after reopening service Runtime Logs."""
    service, path = _service_logs(bench, "web")
    visit(bench, page, path)
    bench.step = "Read the service Runtime Logs Timestamps control"
    expected = _toggle_timestamps(bench, page, service)
    visit(bench, page, path)
    bench.step = "Read the Timestamps control after reopening Runtime Logs"
    _, actual = _timestamps(page)
    check(actual == expected, "The Timestamps control reverted after reopening service Runtime Logs")


def _select_part(page, name):
    try:
        page.keyboard.press("Escape")
        page.get_by_label("Service", exact=True).click(timeout=5000)
        page.get_by_role("option", name=re.compile(rf"^{re.escape(name)}(?:\s|$)")).click(timeout=5000)
        page.wait_for_url(lambda url: parse_qs(urlsplit(url).query).get("service") == [name], timeout=8000)
        settle(page)
    except BrowserTimeout:
        raise CheckFailed("The Service picker did not switch the Timestamps viewer to the selected part") from None


def test_PRPF_49(bench, page):
    """Keep separate Timestamps choices when switching service log views."""
    service, path = _service_logs(bench, "alpha", "beta")
    visit(bench, page, path + "?service=beta")
    bench.step = "Read the initial Timestamps choice for the second service part"
    _, other = _timestamps(page)
    _select_part(page, "alpha")
    expected = _toggle_timestamps(bench, page, service)

    bench.step = "Compare Timestamps after switching between the service parts"
    _select_part(page, "beta")
    _, second = _timestamps(page)
    _select_part(page, "alpha")
    _, first = _timestamps(page)
    failures = []
    if second != other:
        failures.append("The Timestamps choice also changed for the second service part")
    if first != expected:
        failures.append("The Timestamps choice reverted when switching back to the first service part")
    check(not failures, ". ".join(failures))


def test_PRPF_50(bench, page):
    """Keep the domain placeholder when editing a saved preview URL template."""
    host(bench)
    _, uuid, path, _ = create(bench)
    route = f"applications/{uuid}"
    bench.api("PATCH", route, 200, {"domains": "http://preview-source.example.test"})
    path += "/preview-deployments"
    visit(bench, page, path)
    first = "review-{{pr_id}}.{{domain}}"
    field(page, "URL template").fill(first, timeout=5000)
    save_bar(page)
    bench.step = "Check that the API saved the preview domain placeholder"
    wait(lambda: bench.api("GET", route).get("preview_url_template") == first, "the saved URL template", 10)
    visit(bench, page, path)
    bench.step = "Change only the prefix of the reopened URL template"
    control = field(page, "URL template")
    reopened = control.input_value(timeout=5000)
    check(reopened.startswith("review-"), "The reopened URL template lost its saved prefix")
    control.fill(reopened.replace("review-", "check-", 1), timeout=5000)
    save_bar(page)
    bench.step = "Compare the reopened URL template with the API value"
    def edited():
        value = bench.api("GET", route).get("preview_url_template") or ""
        return value if value.startswith("check-") else None

    saved = wait(edited, "the edited URL template", 10)
    visit(bench, page, path)
    bench.step = "Check that the saved URL template still uses the domain placeholder"
    shown_value = field(page, "URL template").input_value(timeout=5000)
    check(saved == "check-{{pr_id}}.{{domain}}" and shown_value == saved,
          "The URL template editor replaced the saved domain placeholder with a fixed host")


def test_PRPF_51(bench, page):
    """Show the restart limit saved for a service application after reopening its settings."""
    if not bench.php and os.environ.get("DATABASE") == "sqlite":
        pytest.skip("Known issue #13207: the service configuration loads the template catalog")
    where, _ = _location(bench)
    route = _service(bench, where, "web")
    part = _part(bench, route, "web")
    service = route.split("/")[1]
    part_uuid = part.split("/")[-1]
    path = f"/project/{where['project_uuid']}/environment/{where['environment_uuid']}/service/{service}"

    def open_part():
        visit(bench, page, f"{path}/{part_uuid}/advanced" if bench.php else path)
        if not bench.php:
            button(page, "Resource settings").click(timeout=5000)

    open_part()
    bench.step = "Save Max restart count for the service application"
    field(page, "Max restart count").fill("7", timeout=5000)
    button(page, "Save changes").click(timeout=5000)
    wait(lambda: str(bench.api("GET", part).get("max_restart_count")) == "7", "the saved Max restart count", 10)
    open_part()
    bench.step = "Compare Max restart count after reopening with the API value"
    actual = field(page, "Max restart count").input_value(timeout=5000)
    check(actual == str(bench.api("GET", part).get("max_restart_count")),
          "Max restart count showed a different value after reopening the service application")


def test_PRPF_52(bench, page):
    """Show the saved disk notification interval when the server settings reopen."""
    server = host(bench)
    route = f"servers/{server}"
    path = f"/server/{server}/advanced"
    key = "server_disk_usage_notification_interval_hours"
    original = bench.api("GET", route)["settings"][key]
    chosen = "13" if str(original) != "13" else "17"
    try:
        visit(bench, page, path)
        bench.step = "Save the server notification interval"
        field(page, "Notification interval (hours)").fill(chosen, timeout=5000)
        save_bar(page)
        wait(lambda: str(bench.api("GET", route)["settings"][key]) == chosen,
             "the saved server notification interval", 10)
        visit(bench, page, path)
        bench.step = "Compare Notification interval after reopening with the API value"
        actual = field(page, "Notification interval (hours)").input_value(timeout=5000)
        check(actual == str(bench.api("GET", route)["settings"][key]),
              "Notification interval showed a different value after reopening the server settings")
    finally:
        bench.api("PATCH", route, 201, {key: original})
