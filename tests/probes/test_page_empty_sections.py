"""Check that normal saved data leaves dashboard sections usable."""

import re
from urllib.parse import urlsplit

from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import check, name
from .test_page_forms import visit


def _visible(page, text):
    return page.get_by_text(text, exact=True).filter(visible=True).count() > 0


def _instance_url(bench, page, value=None):
    visit(bench, page, "/settings")
    # The id can have a suffix, so use the label. Report only fixed names when it is missing.
    field = page.get_by_label(re.compile(r"^\s*URL\s*\*?\s*$")).filter(visible=True)
    try:
        field.first.wait_for(timeout=8000)
    except BrowserTimeout:
        ids = page.locator("main input").evaluate_all("rows => rows.map(row => row.id.slice(0, 24))")
        heads = [text.strip()[:24] for text in page.locator("main h1, main h2, main h3").all_inner_texts()]
        check(False, f"Control failed. No URL field. Page {urlsplit(page.url).path[:30]}, headings {heads[:8]}, fields {ids[:14]}")
    field = field.first
    original = field.input_value(timeout=5000)
    if value is not None and original != value:
        bench.step = "Save the instance URL through Settings"
        field.fill(value, timeout=5000)
        bar = page.locator(".is-dirty").filter(has=page.get_by_role("button", name="Save changes"))
        bar.get_by_role("button", name="Save changes").click(timeout=5000)
        bar.first.wait_for(state="hidden", timeout=7000)
        visit(bench, page, "/settings")
        check(page.get_by_label(re.compile(r"^\s*URL\s*\*?\s*$")).filter(visible=True).first.input_value(timeout=5000) == value, "Actual: Settings did not save the instance URL")
    return original


def _endpoint_menu(page):
    try:
        page.locator("#webhook_endpoint-trigger").click(timeout=5000)
        page.get_by_role("option").filter(visible=True).first.wait_for(timeout=2500)
    except BrowserTimeout:
        pass
    return page.get_by_role("option").filter(visible=True)


def test_PRPH_26(bench, page):
    """Keep GitHub App setup usable when the configured instance address repeats an endpoint."""
    errors = []

    def record(error):
        errors.extend(re.findall(r"svelte\.dev/e/([a-z_]+)", str(error)) or ["other"])

    page.on("pageerror", record)
    original = _instance_url(bench, page)
    visit(bench, page, "/sources")
    bench.step = "Create a local GitHub App source and stop before registration"
    page.get_by_role("button", name="New source", exact=True).click(timeout=5000)
    page.get_by_role("menuitem", name="GitHub App", exact=True).click(timeout=5000)
    page.get_by_label(re.compile(r"^\s*Name\s*\*?\s*$")).filter(visible=True).first.fill(name(), timeout=5000)
    page.get_by_role("button", name="Continue", exact=True).click(timeout=5000)
    page.get_by_text("Automated installation", exact=True).filter(visible=True).first.wait_for(timeout=8000)
    path = urlsplit(page.url).path
    check(path != "/sources", "Control failed. The GitHub App setup page did not open")
    options = _endpoint_menu(page)
    choices = [text.strip().removeprefix("Use ") for text in options.all_inner_texts()]
    check(bool(choices) and _visible(page, "Manual installation") and not errors,
          f"Control failed. GitHub App setup sections or endpoint choices were missing. Page errors {sorted(set(errors))}")
    # Both implementations put the built-in app address last.
    endpoint = choices[-1]
    check(endpoint.startswith(("http://", "https://")) and choices.count(endpoint) == 1 and endpoint != original,
          "Control failed. The built-in address was already listed more than once or already configured")

    try:
        _instance_url(bench, page, endpoint)
        errors.clear()
        visit(bench, page, path)
        bench.step = "Open the endpoint menu after saving the same address"
        options = _endpoint_menu(page)
        matching = options.filter(has_text=re.compile(rf"^\s*Use {re.escape(endpoint)}\s*$"))
        available = matching.count() > 0
        if available:
            try:
                matching.first.click(timeout=2500)
            except BrowserTimeout:
                available = False
        automated = _visible(page, "Automated installation")
        manual = _visible(page, "Manual installation")
        check(automated and manual and available and not errors,
              f"Actual: automated section visible {automated}, manual section visible {manual}, "
              f"endpoint selectable {available}. Svelte page errors {sorted(set(errors))}")
    finally:
        _instance_url(bench, page, original)
