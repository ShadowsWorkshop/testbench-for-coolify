"""Check that dashboard controls read the values saved by their handlers."""
import re
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import CheckFailed, check
from .test_page_forms import visit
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
            return control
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
    control = _timestamps(page)
    before = control.get_attribute("aria-checked")
    check(before in ("true", "false"), "The Timestamps control did not report its initial state")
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
    actual = _timestamps(page).get_attribute("aria-checked")
    check(actual == expected, "The Timestamps control reverted after reopening service Runtime Logs")


def _select_part(page, name):
    try:
        page.keyboard.press("Escape")
        page.get_by_label("Service", exact=True).click(timeout=5000)
        page.get_by_role("option", name=re.compile(rf"^{re.escape(name)}(?:\s|$)")).click(timeout=5000)
        page.wait_for_url(lambda url: parse_qs(urlsplit(url).query).get("service") == [name], timeout=8000)
    except BrowserTimeout:
        raise CheckFailed("The Service picker did not switch the Timestamps viewer to the selected part") from None


def test_PRPF_49(bench, page):
    """Keep separate Timestamps choices when switching service log views."""
    service, path = _service_logs(bench, "alpha", "beta")
    visit(bench, page, path + "?service=beta")
    bench.step = "Read the initial Timestamps choice for the second service part"
    other = _timestamps(page).get_attribute("aria-checked")
    check(other in ("true", "false"), "The second service part did not show a Timestamps state")
    _select_part(page, "alpha")
    expected = _toggle_timestamps(bench, page, service)

    bench.step = "Compare Timestamps after switching between the service parts"
    _select_part(page, "beta")
    second = _timestamps(page).get_attribute("aria-checked")
    _select_part(page, "alpha")
    first = _timestamps(page).get_attribute("aria-checked")
    failures = []
    if second != other:
        failures.append("The Timestamps choice also changed for the second service part")
    if first != expected:
        failures.append("The Timestamps choice reverted when switching back to the first service part")
    check(not failures, ". ".join(failures))
