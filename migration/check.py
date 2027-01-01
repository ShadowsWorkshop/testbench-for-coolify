"""MIG-01 runs a single installation through PHP, Go and PHP again."""
import os
import re
import subprocess
from pathlib import Path
from traceback import extract_tb
from urllib.parse import urlsplit

from ci.images import IMAGE, PHP_VERSION
from migration import seed
from migration.compare import differences
from migration.snapshot import snapshot
from migration.workloads import exercise
from tests.bench import BASE, EMAIL, CheckFailed, check, docker, name, wait
from tests.conftest import browser, instance  # pytest fixtures
from tests.probes.test_compose_apps import git_http  # pytest fixture
from tests.probes.test_page_forms import edit
from tests.probes.test_pages import visit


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

    def run(self, label, fn, *args, **kwargs):
        """Continue independent checks. Never print exception messages, URLs or request data."""
        try:
            value = fn(*args, **kwargs)
        except Exception as exc:
            trace = extract_tb(exc.__traceback__)
            frame = next((f for f in reversed(trace) if "/migration/" in f.filename), trace[0])
            code = re.search(r"got ([1-5]\d\d)\b", str(exc)) if isinstance(exc, CheckFailed) else None
            reason = f"HTTP {code[1]}" if code else type(exc).__name__
            self.fail(f"{label} {reason} {Path(frame.filename).name} line {frame.lineno}")
            return None
        self.checks += 1
        return True if value is None else value

    def compare(self, before, after):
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


def idle(bench):
    # PHP does not consume Go's queues. Check the same counts as Settings > Workers.
    queues = bench.api("GET", "workers")["queues"]
    return queues and not any(q[k] for q in queues for k in ("waiting", "running", "delayed"))


def original_tokens(bench, data):
    for bearer in (None, data.reader):
        check(bench.api("GET", "projects/" + data.project, bearer=bearer)["uuid"] == data.project,
              "The original token cannot read the project")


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


def open_pages(bench, data, report, browser):
    with browser.new_context(base_url=BASE) as context:
        page = context.new_page()
        login(bench, page)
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
        edited = set()
        for label, (path, route) in forms.items():
            value = name()
            if report.run("page and save " + label, edit, bench, page, path, route,
                          {"Description": value}, {"description": value}, ["name", "uuid"]):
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
        data = report.run("prepare server and project", seed.prepare, bench, report)
        assert data
        git = report.run("local Git server", request.getfixturevalue, "git_http")
        report.run("resource setup", seed.resources, bench, data, report, git, tmp_path)
        report.line(f"created {len(data.routes)} resources")
        exercise(bench, data, report, seed=True)
        report.run("1001 additional deployments", seed.history)
        for php in (False, True):
            before = snapshot(bench, data, report)
            if php and not report.run("empty Go queues before return", wait, lambda: idle(bench), "idle worker", 90):
                report.line("BLOCKED return to PHP")
                break
            report.phase = "return-PHP" if php else "Go"
            report.line("replace only the Coolify image")
            if not report.run("change image", change_image, bench, php):
                break
            report.run("startup", startup, bench)
            report.run("old API tokens", original_tokens, bench, data)
            report.compare(before, snapshot(bench, data, report))
            chromium = report.run("Chromium", request.getfixturevalue, "browser")
            edited = chromium and report.run("login and pages", open_pages, bench, data, report, chromium)
            exercise(bench, data, report, edited=edited or set())
        report.line(f"end, checks passed {report.checks}, failures {report.failed}, "
                    f"differences {report.diffs}, notes {report.notes}")
        assert not report.failed and not report.diffs
