"""MIG-01 runs a single installation through PHP, Go and PHP again."""
import os
import re
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from traceback import extract_tb
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from ci.images import IMAGE, PHP_VERSION
from migration import seed
from migration.browser_trace import FormTrace, route as public_route, title as public_title
from migration.compare import differences
from migration.snapshot import snapshot
from migration.workloads import exercise, registry
from tests.bench import BASE, EMAIL, CheckFailed, check, docker, name, wait
from tests.conftest import browser, instance  # pytest fixtures
from tests.probes.test_compose_apps import git_http  # pytest fixture
from tests.probes.test_page_forms import field, settle, visit as visit_form
from tests.probes.test_page_settings import save_bar
from tests.probes.test_pages import visit


class FormError(Exception):
    """The step is a fixed label. The original error stays private."""


class Report:
    def __init__(self, out):
        self.out = out
        self.phase = "PHP"
        self.failed = self.diffs = self.notes = self.checks = 0

    def line(self, text):
        print("SUMMARY: MIG-01", self.phase, text, file=self.out, flush=True)

    def fail(self, text):
        self.failed += 1
        self.line("FAIL " + text)

    def run(self, label, fn, *args, note_only=False, **kwargs):
        """Continue independent checks. Never print exception messages, URLs or request data."""
        try:
            value = fn(*args, **kwargs)
        except Exception as exc:
            if isinstance(exc, FormError):
                label += " " + exc.args[0]
                exc = exc.__cause__
            trace = extract_tb(exc.__traceback__)
            frame = next((f for f in reversed(trace) if "/migration/" in f.filename and f.name != "run"),
                         trace[-1])
            code = re.search(r"got ([1-5]\d\d)\b", str(exc)) if isinstance(exc, CheckFailed) else None
            if code:
                reason = f"HTTP {code[1]}"
            elif isinstance(exc, BrowserTimeout):
                reason = "browser timeout"
            elif isinstance(exc, BrowserError):
                reason = "browser error"
            elif isinstance(exc, CheckFailed):
                reason = "timeout" if str(exc).endswith("Still unavailable") else "check failed"
            else:
                reason = type(exc).__name__
            message = f"{label} {reason} {Path(frame.filename).name} line {frame.lineno}"
            if note_only:
                self.line("NOTE " + message)
            else:
                self.fail(message)
            return None
        if not note_only:
            self.checks += 1
        return True if value is None else value

    def compare(self, before, after):
        self.line(f"running Sentinel containers before {int('Docker coolify-sentinel' in before)} "
                  f"after {int('Docker coolify-sentinel' in after)}")
        changes = differences(before, after)
        for (kind, path, change), count in sorted(changes.items()):
            self.line(f"{kind} {path} {change} count {count}")
            if kind == "DIFF":
                self.diffs += count
            else:
                self.notes += count
        self.line(f"comparison complete, {len(changes)} groups of differences and notes")


def change_image(bench, php):
    # backend/README.md and scripts/upgrade-test replace()/forward(). The production
    # entrypoint runs migrate, start:seeder and app:init against the existing database.
    digest = os.environ["DIGEST" if php else "GO_DIGEST"]
    check(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "Invalid digest")
    subprocess.run(["sudo", "env", "DIGEST=" + digest, "docker", "compose", "--env-file",
                    "/data/coolify/source/.env", "-f", "ci/compose.yml", "--profile", "postgres",
                    "up", "-d", "--no-deps", "--pull", "never", "--wait", "--wait-timeout", "180", "coolify"],
                   check=True, timeout=210, capture_output=True)
    check(docker("inspect", "coolify", "-f", "{{.Config.Image}}") == IMAGE + "@" + digest, "Wrong image")
    check(docker("exec", "coolify", "printenv", "DB_CONNECTION") == "pgsql", "Wrong database")
    bench.php = php
    os.environ["CLUSTER"] = "php" if php else "migration"


def startup(bench):
    if bench.php:
        check(bench.api("GET", "version") == PHP_VERSION, "Wrong PHP version")
        status = docker("exec", "coolify", "php", "artisan", "migrate:status", "--no-ansi")
        check("Pending" not in status, "Pending migrations")
        return

    def initialized():
        logs = docker("logs", "coolify", logs=True)
        for i in (1, 2, 3):
            check(f"Step {i} of 3 failed" not in logs, "Go initialization failed")
        return all(f"Step {i} of 3 is complete" in logs for i in (1, 2, 3))

    wait(initialized, "Go initialization", 120)
    wait(lambda: any(n["state"] == "running" for n in bench.api("GET", "workers")["nodes"]), "Go worker")


def observe_queues(bench, report):
    # Status counts due jobs as waiting. Jobs scheduled for later do not block the return.
    known = ("inbox", "high", "deployments", "crons", "webhooks", "sentinel", "default", "maintenance")
    start = time.monotonic()
    initial = None
    while True:
        status = bench.api("GET", "workers")
        queues = status["queues"]
        check(queues, "No queue information")
        busy = any(q["waiting"] or q["running"] for q in queues)
        active = {job["id"] for job in status["queued_jobs"] or []}
        active.update(job["id"] for node in status["nodes"] or [] for job in node.get("jobs") or [])
        elapsed = int(time.monotonic() - start)
        if initial is None or not busy or elapsed >= 30:
            for q in queues:
                label = q["name"] if q["name"] in known else "other"
                report.line(f"queue {label} at {elapsed}s waiting {int(q['waiting'])} "
                            f"running {int(q['running'])} delayed {int(q['delayed'])}")
        if not busy:
            report.line("NOTE no active Go jobs. Future jobs can remain scheduled.")
            return
        if initial is None:
            initial = active
        if elapsed >= 30:
            report.line(f"WARN returning to PHP with active work. Same visible jobs {len(initial & active)}. "
                        "A worker stall is unconfirmed.")
            return
        time.sleep(2)


def original_tokens(bench, data):
    for bearer in (None, data.reader):
        check(bench.api("GET", "projects/" + data.project, bearer=bearer)["uuid"] == data.project,
              "The original token cannot read the project")


def dismiss_release(bench, page):
    """Acknowledge only the optional What's new dialog."""
    dialog = page.locator('dialog[open][aria-labelledby="release-title"]')
    try:
        dialog.wait_for(state="visible", timeout=3000)
    except BrowserTimeout:
        return False
    button = dialog.get_by_role("button", name="Got it", exact=True)
    if bench.php:
        button.click(timeout=3000)
    else:
        # ReleaseAnnouncement.svelte closes before the server records the dismissal.
        url = BASE + "/shell/whats-new/announcement/dismiss"
        with page.expect_response(lambda r: r.url == url and r.request.method == "POST", timeout=5000) as ack:
            button.click(timeout=3000)
        check(ack.value.ok, f"Release dismissal got {ack.value.status}")
    dialog.wait_for(state="hidden", timeout=3000)
    return True


def login(bench, page):
    page.set_default_timeout(12000)
    page.goto("/login")
    if bench.php:
        form = page.locator('form[action="/login"]')
        form.locator('input[name="email"]').fill(EMAIL)
        form.locator('input[name="password"]').fill(os.environ["BENCH_PASSWORD"])
        submit = form.locator('button[type="submit"]')
    else:
        page.get_by_label("Email", exact=True).fill(EMAIL)
        page.get_by_label("Password", exact=True).fill(os.environ["BENCH_PASSWORD"])
        submit = page.get_by_role("button", name="Login", exact=True)
    with page.expect_response(lambda r: r.url == BASE + "/login" and r.request.method == "POST") as response:
        submit.click()
    check(response.value.status in (302, 303), "Login failed")
    shell = page.locator("main.app-main")
    skip = page.get_by_role("button", name="Skip setup", exact=True)
    shell.or_(skip).first.wait_for()
    if skip.is_visible():
        skip.click()
    shell.wait_for()
    dismiss_release(bench, page)


def signed_in_page(bench, context):
    page = context.new_page()
    page.add_init_script("""if (location.origin === "http://127.0.0.1:8000") {
        localStorage.setItem("popupSponsorship", String(Date.now()));
        localStorage.setItem("popupNotification", String(Date.now()));
        localStorage.setItem("popupRealtime", "disabled");
    }""")
    login(bench, page)
    return page


def keep_php_tab(stack, browser, bench, data):
    """Keep the original PHP document open through the switch, separate from both Go logins."""
    context = stack.enter_context(browser.new_context(base_url=BASE))
    page = signed_in_page(bench, context)
    visit_form(bench, page, f"/project/{data.project}/edit")
    control = field(page, "Description")
    control.click(timeout=5000)
    control.press("Tab")
    return stack.enter_context(FormTrace(page))


def inspect_php_tab(trace, report, bench, data):
    """Inspect the retained tab without saving stale data. Then reload as a user would."""
    page = trace.page
    trace.start = time.monotonic()
    main = page.locator("main.app-main")
    control = main.get_by_label(re.compile(r"^\s*Description\s*\*?\s*$")).filter(visible=True).first
    before = "Description is absent"
    if control.count():
        try:
            trace.focus(control)
            before = "Description accepts a click"
        except BrowserError:
            before = "Description cannot be clicked"
    trace.publish(report, "open PHP tab after switch")
    response = page.reload()
    settle(page)
    if dismiss_release(bench, page):
        report.line("NOTE open PHP tab dismissed the release dialog after manual reload")
    status = response.status if response else 0
    url = public_route(page.url)
    if url == "/login":
        after = "the login page appears"
    elif status == 200 and control.count():
        save_description(bench, page, f"/project/{data.project}/edit", "projects/" + data.project,
                         report, "project", trace, already_open=True)
        after = "Description saved and verified"
    else:
        after = "Description is absent"
    report.line(f"NOTE browser open PHP tab {before}, after manual reload {after}. "
                f"HTTP {status} URL {url} title {public_title(page.title())} dashboard {main.count()}")


def save_description(bench, page, path, route, report, label, trace=None, *, already_open=False):
    """Save through the dashboard and verify the API and a full reload."""
    step = "read before edit"
    try:
        before = bench.api("GET", route)
        value = name()
        if not already_open:
            step = "open form"
            visit_form(bench, page, path)
        actual = urlsplit(page.url).path
        step = "redirect to login" if actual == "/login" else "unexpected redirect"
        check(actual == path, "Unexpected redirect")
        step = "dashboard session"
        main = page.locator("main.app-main")
        main.wait_for(timeout=5000)
        step = "locate Description"
        control = field(page, "Description", scope=main)
        step = "edit Description"
        check(control.is_editable(), "Read-only field")
        if bench.php:
            control.fill(value, timeout=5000)
            control.press("Tab", timeout=5000)
            step = "click Save changes"
            save_bar(page)
        else:
            # Keep focus on the Svelte input. Tab can move to another control.
            step = "focus Description"
            trace.focus(control)
            step = "type Description"
            control.press("ControlOrMeta+a")
            page.keyboard.insert_text(value)
            step = "Description edit lost"
            check(control.input_value() == value, "Input changed")
            # UnsavedBar.svelte keeps clean bars in the DOM with opacity zero.
            # A visible role alone can match one that ignores pointer events.
            active = main.locator(".is-dirty:not(.is-saving)")
            button = active.get_by_role("button", name="Save changes").filter(visible=True).first
            step = "check Save changes"
            try:
                # Check actionability without submitting twice on a slow response.
                button.click(trial=True, timeout=3000)
            except BrowserTimeout:
                step = "Description edit lost"
                check(control.input_value() == value, "Input changed")
                if not active.count():
                    reason = "no active save bar"
                elif not button.count():
                    reason = "no visible save button"
                elif not button.is_enabled():
                    reason = "disabled save button"
                else:
                    reason = "blocked save button"
                report.line(f"form {label} {reason}, using Enter")
                step = "save with Enter"
                control.press("Enter")
            else:
                step = "click active Save changes"
                save_bar(active)
        step = "verify API description"
        wait(lambda: bench.api("GET", route).get("description") == value, "saved description", 10)
        step = "check unchanged fields"
        after = bench.api("GET", route)
        check(all(before.get(k) == after.get(k) for k in ("name", "uuid")), "Unrelated change")
        if trace and trace.replay:
            # Keep our own verification reload out of the ten-second comparison.
            report.run("new login browser diagnosis", trace.publish, report, "new login " + label)
        step = "reload form"
        response = page.reload()
        check(response is not None and response.status == 200 and urlsplit(page.url).path == path, "Reload failed")
        step = "verify reloaded Description"
        control.wait_for(timeout=5000)
        check(control.input_value() == value, "Wrong saved description")
    except Exception as exc:
        raise FormError(step) from exc


def go_forms(bench, page, forms, report, session, replay=None):
    """Trace the first failure and repeat that form first in the independent login."""
    edited = set()
    first_failure = None
    for label in sorted(forms, key=lambda key: key != replay):
        path, route = forms[label]
        with FormTrace(page, replay=label == replay) as trace:
            if report.run(session + " page and save " + label, save_description,
                          bench, page, path, route, report, label, trace):
                edited.add(label)
            elif first_failure is None:
                first_failure = label
                if not trace.published:
                    report.run(session + " browser diagnosis", trace.publish, report, session + " " + label)
    report.line(f"{session} saved and reloaded {len(edited)} of {len(forms)} forms")
    return edited, first_failure


def open_pages(bench, data, report, browser):
    with browser.new_context(base_url=BASE) as context:
        page = signed_in_page(bench, context)
        report.line("original password accepted")
        project = "/project/" + data.project
        base = project + "/environment/" + data.production
        pages = {"project": project, "environment": base, "team members": "/team/members",
                 "keys": "/security/private-key", "storage": "/storages"}
        forms = {
            "project": (project + "/edit", "projects/" + data.project),
            "environment": (base + "/edit", f"projects/{data.project}/{data.production}"),
            "server": ("/server/" + data.server, "servers/" + data.server),
            "team": ("/team", "teams/current"),
        }
        for label, route in data.routes.items():
            group, uuid = route.split("/")
            forms[label] = (f"{base}/{group[:-1]}/{uuid}", route)
        for label, path in pages.items():
            problem = visit(page, path)
            if problem or urlsplit(page.url).path != path:
                report.fail("page " + label + " " + (problem or "redirect"))
        if not bench.php:
            # Run 3 already used a new context after the switch. Repeat its five
            # preceding visits here, then go directly to the form in a second login.
            selected = {key: forms[key] for key in ("project", "environment", "server")}
            edited, failed = go_forms(bench, page, selected, report, "first login")
            with browser.new_context(base_url=BASE) as fresh:
                clean = signed_in_page(bench, fresh)
                report.line("new context and new login accepted, direct form visit")
                retried, _ = go_forms(bench, clean, selected, report, "new login", failed)
            if failed:
                result = "saved after new login" if failed in retried else "failed in both Go logins"
                report.line(f"browser comparison {failed} {result}")
            return edited | retried
        edited = set()
        for label, (path, route) in forms.items():
            if report.run("page and save " + label, save_description, bench, page, path, route, report, label):
                edited.add(label)
        report.line(f"saved and reloaded {len(edited)} of {len(forms)} forms")
        return edited


def test_MIG_01(request, tmp_path):
    """Keep a busy PHP installation usable after changing to Go and back."""
    with os.fdopen(3, "w", closefd=False) as out:
        report = Report(out)
        report.line("SKIP instance SQLite. scripts/install.sh supports SQLite only at installation.")
        bench = report.run("seeded owner and PHP version", request.getfixturevalue, "instance")
        assert bench
        if report.run("fixture image and registry", registry):
            report.line("fixture image present locally and in the registry")
        data = report.run("prepare server and project", seed.prepare, bench, report)
        assert data
        git = report.run("local Git server", request.getfixturevalue, "git_http")
        report.run("resource setup", seed.resources, bench, data, report, git, tmp_path)
        report.line(f"created {len(data.routes)} resources")
        exercise(bench, data, report, seed=True)
        report.run("1001 additional deployments", seed.history)
        chromium = report.run("Chromium", request.getfixturevalue, "browser")
        for php in (False, True):
            with ExitStack() as stack:
                old = None
                if not php and chromium:
                    old = report.run("keep PHP tab open", keep_php_tab, stack, chromium, bench, data, note_only=True)
                before = snapshot(bench, data, report)
                if php:
                    report.run("observe Go queues before return", observe_queues, bench, report)
                report.phase = "return-PHP" if php else "Go"
                report.line("replace only the Coolify image")
                if not report.run("change image", change_image, bench, php):
                    break
                report.run("startup", startup, bench)
                report.run("old API tokens", original_tokens, bench, data)
                report.compare(before, snapshot(bench, data, report))
                if old:
                    report.run("inspect open PHP tab", inspect_php_tab, old, report, bench, data, note_only=True)
            edited = chromium and report.run("login and pages", open_pages, bench, data, report, chromium)
            exercise(bench, data, report, edited=edited or set())
        report.line(f"end, checks passed {report.checks}, failures {report.failed}, "
                    f"differences {report.diffs}, notes {report.notes}")
        assert not report.failed and not report.diffs
