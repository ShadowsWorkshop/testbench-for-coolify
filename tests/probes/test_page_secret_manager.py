"""Choose a secret manager token on the Environment variables page.

The token and the Vault stand-in are local fixtures. Nothing is deployed.
"""

import re

from ..bench import CheckFailed, check, wait
from .test_page_actions import _page_path
from .test_page_forms import shown, visit
from .test_secret_links import _app, _link, provider  # noqa: F401 (fixture)

FIELDS = ("KV v2 mount", "Secret path")


def _state(page, fields):
    """Wait for the fields, then report the title of the section and the visible fields."""
    def count():
        return sum(page.get_by_label(re.compile(rf"^\s*{re.escape(label)}\s*\*?\s*$")).filter(visible=True).count() == 1
                   for label in FIELDS)

    try:
        wait(lambda: count() == fields, "the settings of the secret manager", 15)
    except CheckFailed:
        pass
    title = page.get_by_text("Secret manager", exact=True).filter(visible=True).count() > 0
    return "shown" if title else "missing", count()


def test_PRPH_24(bench, page, provider):
    """Show the settings of a secret manager source that was chosen on the page."""
    # secretmanager LinkToken stores no settings while the user selects the token.
    # SecretManagerLinks.svelte:49,59-61,134 binds the missing value to ui/Input.svelte:70.
    errors = []
    page.on("pageerror", lambda error: errors.append(
        (re.findall(r"svelte\.dev/e/([a-z_]+)", str(error)) or ["other"])[0]))
    app, control = _app(bench), _app(bench)

    def address(route):
        row = bench.api("GET", route)
        for project in bench.api("GET", "projects"):
            for env in bench.api("GET", f"projects/{project['uuid']}/environments"):
                detail = bench.api("GET", f"projects/{project['uuid']}/{env['uuid']}")
                if any(item["uuid"] == row["uuid"] for item in detail.get("applications") or []):
                    return _page_path(project["uuid"], env["uuid"], "application", row["uuid"]) + "/environment-variables"
        check(False, "Control failed. The application has no page address")

    paths = [address(route) for route in (control, app)]
    _link(bench, provider, control, {"PROBE": "value"})
    bench.step = "Open the page of the application with complete settings"
    visit(bench, page, paths[0])
    before = _state(page, 2)
    check(before == ("shown", 2) and not errors, f"Control failed. Complete settings show {before}, page errors {errors}")

    visit(bench, page, paths[1])
    bench.step = "Choose the secret manager token"
    shown(page.locator("#integration_token_uuid-trigger"), "the token list").click()
    shown(page.get_by_role("option").filter(visible=True, has_text="ault"), "the token option").click()
    wait(lambda: bench.api("GET", app + "/secret-manager"), "the saved source", 15)
    bench.step = "Look for the settings of the new source"
    chosen = _state(page, 2)
    page.reload()
    again = _state(page, 2)
    variables = page.get_by_text("Environment variables", exact=False).filter(visible=True).count()
    empty = not page.locator("main").first.inner_text().strip() if page.locator("main").count() else True
    check(chosen == again == ("shown", 2) and not errors,
          f"Actual: source saved. After the choice: section {chosen[0]}, {chosen[1]} of 2 fields. After a reload: "
          f"section {again[0]}, {again[1]} of 2 fields, "
          f"complete page empty {empty}, texts about environment variables {variables}. Page errors {sorted(set(errors))}")
