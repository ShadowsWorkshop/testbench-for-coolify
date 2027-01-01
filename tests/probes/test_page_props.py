"""Check that dashboard controls read the values saved by their handlers."""
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import CheckFailed, check, wait
from .test_page_forms import shown, visit
from .test_page_settings import button
from .test_variables_scope import _location, _service, _service_start


def _timestamps(page):
    control = page.get_by_role("menuitemcheckbox", name="Timestamps", exact=True)
    if not control.is_visible():
        button(page, "View").click(timeout=5000)
    return shown(control, "the Timestamps control in Runtime Logs")


def test_PRPF_48(bench, page):
    """Keep the Timestamps choice after reopening service Runtime Logs."""
    where, _ = _location(bench)
    route = _service(bench, where, "web")
    _service_start(bench, route, ("web",))
    service = route.split("/")[1]
    path = f"/project/{where['project_uuid']}/environment/{where['environment_uuid']}/service/{service}/logs"
    visit(bench, page, path)
    bench.step = "Read the service Runtime Logs Timestamps control"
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
    wait(lambda: _timestamps(page).get_attribute("aria-checked") == expected, "the changed Timestamps state", 8)

    visit(bench, page, path)
    bench.step = "Read the Timestamps control after reopening Runtime Logs"
    actual = _timestamps(page).get_attribute("aria-checked")
    check(actual == expected, "The Timestamps control reverted after reopening service Runtime Logs")
