import json
import os
import re
import time
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from .bench import BASE, EMAIL, Bench, CheckFailed

OUT = Path("results")
records = {}
started = time.monotonic()


def pytest_collection_modifyitems(items):
    wanted = os.environ["CASES"].split()
    found = {item.name.removeprefix("test_").replace("_", "-"): item for item in items}
    if len(found) != len(items) or not set(wanted) <= found.keys():
        raise pytest.UsageError("Missing or duplicate case IDs")
    items[:] = [found[key] for key in wanted]


@pytest.fixture(scope="session")
def instance():
    if os.environ.get("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted":
        pytest.exit("Only disposable GitHub-hosted runners are supported")
    bench = Bench()
    try:
        bench.start()
        yield bench
    finally:
        bench.http.close()


@pytest.fixture
def bench(instance):
    instance.step = "Start scenario"
    return instance


@pytest.fixture(scope="session")
def browser(instance):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        yield browser
        browser.close()


@pytest.fixture
def page(bench, browser, request):
    bench.step = "Sign in and open dashboard"
    context = browser.new_context(base_url=BASE)
    request.node.page = tab = context.new_page()
    tab.set_default_timeout(15000)
    # Coolify reads these dismissals on mount. A late popup can cover Log out after reload.
    tab.add_init_script(f"""
        if (location.origin === {json.dumps(BASE)}) {{
            const now = String(Date.now());
            localStorage.setItem("popupSponsorship", now);
            localStorage.setItem("popupNotification", now);
            localStorage.setItem("popupRealtime", "disabled");
        }}
    """)
    # Capture a browser timeline without headers, payloads, URL parameters or DOM snapshots.
    request.node.events = events = []
    tab.on("response", lambda r: events.append([round(time.monotonic() - started, 2),
                                               r.request.resource_type, r.status]))
    try:
        tab.goto("/login")
        if bench.php:
            form = tab.locator('form[action="/login"]')
            form.locator('input[name="email"]').fill(EMAIL)
            form.locator('input[name="password"]').fill(os.environ["BENCH_PASSWORD"])
            form.locator('button[type="submit"]').click()
        else:
            tab.get_by_label("Email", exact=True).fill(EMAIL)
            tab.get_by_label("Password", exact=True).fill(os.environ["BENCH_PASSWORD"])
            tab.get_by_role("button", name="Login", exact=True).click()
        tab.wait_for_url(re.compile(r"/(?:onboarding)?$"))
        if tab.url.endswith("/onboarding"):
            tab.get_by_role("button", name="Skip setup").click()
            tab.wait_for_url(BASE + "/")
        tab.get_by_role("main").wait_for()
        yield tab
    finally:
        context.close()


def evidence(item, key):
    inputs = dict(database=os.environ["DATABASE"], cluster=os.environ["CLUSTER"], test_id=key,
                  suite="full" if os.environ["FUZZ_ROUNDS"] == "4" else "standard",
                  fuzz_seed=os.environ["FUZZ_SEED"])
    if inputs["cluster"] != "php":
        inputs["image"] = os.environ["DIGEST"]
    (OUT / f"{key}-replay.json").write_text(json.dumps(inputs, indent=2))
    if not hasattr(item, "page"):
        return
    (OUT / f"{key}-browser.json").write_text(json.dumps(item.events))
    page = item.page
    # Only synthetic project screens. Never capture authentication, logs or variable forms.
    if page.is_closed() or page.url not in (BASE + "/", BASE + "/projects"):
        return
    try:
        page.screenshot(path=OUT / f"{key}.png", timeout=3000,
                        mask=[page.locator("input, textarea, pre, code, [contenteditable]")])
    except Exception:
        pass  # The original failure is more important than a screenshot.


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    report = (yield).get_result()
    key = item.name.removeprefix("test_").replace("_", "-")
    record = records.setdefault(key, {"id": key, "status": "blocked", "seconds": 0})
    record["seconds"] = round(record["seconds"] + report.duration, 3)
    record[report.when] = round(report.duration, 3)
    if report.failed or report.skipped:
        error = call.excinfo.value if call.excinfo else None
        detail = str(error) if isinstance(error, CheckFailed) else type(error).__name__
        step = getattr(item.funcargs.get("bench"), "step", "Instance or browser setup")
        # An unexpected runner or harness exception must not suppress the next scheduled run.
        failed = report.when == "call" and isinstance(error, AssertionError)
        record.update(status="failed" if failed else "blocked",
                      detail=f"{report.when} / {step} / {detail}")
    elif report.when == "call":
        record["status"] = "passed"
    if report.when == "teardown" or report.failed or report.skipped:
        (OUT / "cases.json").write_text(json.dumps(list(records.values()), indent=2))
    if report.failed or report.skipped:
        evidence(item, key)
