import json
import os
import time
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from ci.known import known_issue
from .bench import BASE, EMAIL, Bench, CheckFailed, check, open_screen

OUT = Path("results")
records = {}
started = time.monotonic()


def case_id(item):
    if item.name.startswith("test_hunt["):
        return item.callspec.params["case"]
    return item.name.removeprefix("test_").replace("_", "-")


def pytest_collection_modifyitems(items):
    wanted = os.environ["CASES"].split()
    found = {case_id(item): item for item in items}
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
    bench.step = "Open browser context"
    # The probes share one login, because Coolify limits the logins per minute.
    probe = "/probes/" in request.node.nodeid
    state = getattr(bench, "probe_login", None) if probe else None
    context = browser.new_context(base_url=BASE, storage_state=state)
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

    # Keep only event kinds and timing. Error messages and URLs can contain user data.
    def mark(kind):
        events.append([round(time.monotonic() - started, 2), kind, None])

    tab.on("pageerror", lambda _: mark("page-error"))
    tab.on("requestfailed", lambda r: mark("failed-" + r.resource_type))
    tab.on("crash", lambda _: mark("page-crash"))
    try:
        if state:
            bench.step = "Open the dashboard with the shared login"
            tab.goto("/projects")
            tab.locator("main.app-main").wait_for()
            yield tab
            return
        bench.step = "Load login form"
        tab.goto("/login")
        bench.step = "Fill seeded account login form"
        if bench.php:
            form = tab.locator('form[action="/login"]')
            form.locator('input[name="email"]').fill(EMAIL)
            form.locator('input[name="password"]').fill(os.environ["BENCH_PASSWORD"])
            submit = form.locator('button[type="submit"]')
        else:
            tab.get_by_label("Email", exact=True).fill(EMAIL)
            tab.get_by_label("Password", exact=True).fill(os.environ["BENCH_PASSWORD"])
            submit = tab.get_by_role("button", name="Login", exact=True)
        bench.step = "Submit login and wait for the server response"
        with tab.expect_response(lambda r: r.url == BASE + "/login" and r.request.method == "POST") as login:
            submit.click()
        check(login.value.status in (302, 303), f"Login returned HTTP {login.value.status}")

        # Both the guest and onboarding layouts also have a main element.
        shell = tab.locator("main.app-main")
        skip = tab.get_by_role("button", name="Skip setup", exact=True)
        landing = shell.or_(skip).first
        bench.step = "Wait for dashboard or first-run setup"
        landing.wait_for()
        if bench.php and shell.is_visible():
            # A fresh PHP team can be sent to onboarding on its first protected page.
            bench.step = "Check first protected navigation after PHP login"
            tab.goto("/projects")
            landing.wait_for()
        if skip.is_visible():
            bench.step = "Skip first-run setup and verify dashboard"
            skip.click()
            shell.wait_for()
            tab.wait_for_url(BASE + "/")
        bench.step = "Confirm access to the signed-in application"
        if bench.php and tab.url != BASE + "/projects":
            open_screen(tab, "/projects")
        elif not bench.php:
            tab.wait_for_url(BASE + "/")
        shell.wait_for()
        if probe:
            bench.probe_login = context.storage_state()
        yield tab
    except Exception:
        # Setup failed. Look at the page before closing it, pytest reports the error later.
        request.node.login = login_view(tab)
        raise
    finally:
        context.close()


def deployment_view(page):
    if page.is_closed():
        return {"closed": True}
    try:
        return {
            "shells": page.locator("main.app-main").count(),
            "history_rows": page.locator(".deployment-table-row").count(),
            "active_rows": page.locator(".deployment-table-row.data-table-row-active").count(),
            "toolbars": page.locator("#screen .logs-viewer-toolbar").count(),
            "log_containers": page.locator("#logsContainer").count(),
            "log_regions": page.get_by_role("region", name="Deployment logs").count(),
            "log_lines": page.locator("#logsContainer [data-log-line]").count(),
        }
    except Exception:
        # The frame can disappear while collecting diagnostics. Preserve the assertion.
        return {"unavailable": True}


def login_view(page):
    """Tell a blank page from a form that is present but not usable. Counts only, no text."""
    try:
        email = page.get_by_label("Email", exact=True)
        return {
            "ready_state": page.evaluate("document.readyState"),
            "elements": page.locator("body *").count(),
            "forms": page.locator("form").count(),
            "inputs": page.locator("input").count(),
            "email_fields": email.count(),
            "email_usable": email.count() == 1 and email.is_visible() and email.is_editable(timeout=1000),
        }
    except Exception:
        return {"unavailable": True}


def evidence(item, key):
    inputs = dict(database=os.environ["DATABASE"], cluster=os.environ["CLUSTER"], test_id=key,
                  suite="full" if os.environ["FUZZ_ROUNDS"] == "4" else "standard",
                  fuzz_seed=os.environ["FUZZ_SEED"])
    if key.startswith("H-"):
        inputs["suite"] = "hunt"
    if inputs["cluster"] != "php":
        inputs["image"] = os.environ["DIGEST"]
    (OUT / f"{key}-replay.json").write_text(json.dumps(inputs, indent=2))
    if not hasattr(item, "page"):
        return
    if key == "UI-07":
        (OUT / "UI-07-view.json").write_text(json.dumps(deployment_view(item.page)))
    page = item.page
    if hasattr(item, "login"):
        (OUT / f"{key}-login.json").write_text(json.dumps(item.login))
    (OUT / f"{key}-browser.json").write_text(json.dumps(item.events))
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
    key = case_id(item)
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
        profile = "php" if os.environ["CLUSTER"] == "php" else os.environ["DATABASE"]
        issue = known_issue(key, profile, detail) if failed else None
        if issue:
            record.update(status="known", issue=issue)
            # Pytest counts this as an expected failure, so the job stays green.
            report.outcome = "skipped"
            report.wasxfail = issue
    elif report.when == "call":
        record["status"] = "passed"
    if report.when == "teardown" or report.failed or report.skipped:
        (OUT / "cases.json").write_text(json.dumps(list(records.values()), indent=2))
    if report.failed or report.skipped:
        evidence(item, key)
