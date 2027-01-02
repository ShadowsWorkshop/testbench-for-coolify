"""Check the stop countdown and the file selected for a database import."""

import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import pytest

from ..bench import check, docker, open_screen
from ..running import IMAGE, host
from .test_image_reports import fixture_registry, row_id, sql
from .test_page_action_results import stopped_postgres
from .test_page_lists_errors import project_resources
from .test_page_team_roles import dismiss_release
from .test_page_tokens_terminal import page_errors


@contextmanager
def import_form(bench, page):
    dismiss_release(bench, page)
    with stopped_postgres(bench) as (_, path), TemporaryDirectory(prefix="bench-import-") as folder:
        folder = Path(folder)
        # The runner's database server reads the files over localhost SSH.
        folder.chmod(0o755)
        existing = folder / "actual.sql"
        existing.write_text("SELECT 1;\n")
        existing.chmod(0o644)
        open_screen(page, path + "/backups")
        page.get_by_role("button", name="Import backup", exact=True).click(timeout=6000)
        dialog = page.get_by_role("dialog", name="Import backup", exact=True)
        field = dialog.get_by_label("File path on the server", exact=True)
        field.wait_for(timeout=6000)
        yield dialog, field, str(existing), str(folder / "missing.sql")


def test_PRFP_97(bench, page, page_errors):
    """Show a stop countdown that accounts for both application containers."""
    host(bench)
    fixture_registry(bench)
    dismiss_release(bench, page)
    with project_resources(bench) as (_, app):
        route, path = app(workload=True)
        uuid = route.rsplit("/", 1)[-1]
        app_id = row_id("applications", uuid)
        sql(f"UPDATE application_settings SET stop_grace_period = 10 WHERE application_id = {app_id}")
        sql(f"UPDATE applications SET status = 'running:unknown' WHERE id = {app_id}")
        label = f"coolify.applicationUuid={uuid}"
        launched = []
        try:
            bench.step = "Start two application containers that need the full stop grace period"
            for index in (1, 2):
                container = f"{uuid}-countdown-{index}"
                docker("run", "-d", "--name", container, "--label", label, "--label", "coolify.managed=true",
                       "--entrypoint", "/bin/sh", IMAGE, "-c", "trap '' TERM; while :; do sleep 1; done")
                launched.append(container)
            check(len(docker("ps", "-q", "--filter", f"label={label}").splitlines()) == 2,
                  "Docker did not start both fixture containers")

            bench.step = "Stop the application from its dashboard and wait for the countdown"
            open_screen(page, path)
            page.get_by_role("button", name="More actions", exact=True).filter(visible=True).click(timeout=5000)
            page.get_by_role("menuitem", name="Stop", exact=True).filter(visible=True).click(timeout=5000)
            dialog = page.get_by_role("dialog", name="Confirm Application Stopping?", exact=True)
            dialog.get_by_role("button", name="Continue", exact=True).click(timeout=5000)
            dialog.get_by_role("button", name="Confirm", exact=True).click(timeout=5000)
            countdown = page.get_by_text(re.compile(r"^Stopping \d+/\d+s$")).filter(visible=True)
            countdown.first.wait_for(timeout=7000)
            elapsed = countdown.first.inner_text(timeout=3000)
            countdown.first.wait_for(state="hidden", timeout=26000)
            page.wait_for_timeout(1500)
            running = len(docker("ps", "-q", "--filter", f"label={label}").splitlines())
            check(running == 0, f"The numerical countdown ended after showing {elapsed}, but {running} containers are still running")
        finally:
            for container in launched:
                if docker("ps", "-aq", "--filter", f"name=^{container}$"):
                    docker("rm", "-f", container)


def test_PRFP_98(bench, page, page_errors):
    """Disable restore when a replacement server path fails the file check."""
    with import_form(bench, page) as (dialog, field, existing, missing):
        check_file = dialog.get_by_role("button", name="Check file", exact=True).filter(visible=True)
        restore = dialog.get_by_role("button", name=re.compile(r"^Restore from file$", re.I)).filter(visible=True)
        bench.step = "Check a server backup that exists and verify Restore is available"
        field.fill(existing, timeout=3000)
        check_file.click(timeout=4000)
        restore.wait_for(timeout=7000)
        dialog.get_by_text(existing, exact=True).wait_for(timeout=4000)

        bench.step = "Replace the path with a missing file and wait for the refusal"
        field.fill(missing, timeout=3000)
        check_file.click(timeout=4000)
        page.get_by_text("The file does not exist or has been deleted.", exact=True).filter(visible=True).first.wait_for(timeout=8000)
        page.wait_for_timeout(800)
        check(not restore.count() or not restore.first.is_enabled(),
              "The new path was refused, but Restore from file is still enabled for the old selection")


def test_PRFP_99(bench, page, page_errors):
    """Ignore a successful file check if its server path changed while it was pending."""
    if bench.php:
        pytest.skip("PHP checks the file through Livewire and has no standalone browser response to delay")
    with import_form(bench, page) as (dialog, field, existing, missing):
        check_file = dialog.get_by_role("button", name="Check file", exact=True).filter(visible=True)
        restore = dialog.get_by_role("button", name=re.compile(r"^Restore from file$", re.I)).filter(visible=True)
        pending = []

        def matches(url):
            return urlsplit(url).path.endswith("/check-file")

        def hold(route):
            pending.append(route)

        page.route(matches, hold)
        try:
            bench.step = "Start checking the existing file but hold the dashboard request"
            field.fill(existing, timeout=3000)
            check_file.click(timeout=4000)
            for _ in range(20):
                if pending:
                    break
                page.wait_for_timeout(200)
            check(len(pending) == 1, "The file check did not send one request")
            reply = pending[0].fetch(timeout=5000)
            check(reply.ok and reply.json().get("ok") is True, "The existing file did not pass the server check")

            bench.step = "Change the path before delivering the successful reply for the old path"
            field.fill(missing, timeout=3000)
            pending.pop().fulfill(response=reply)
            page.wait_for_timeout(1200)
            check(field.input_value(timeout=3000) == missing, "The late response replaced the path in the input")
            check(not restore.count() or not restore.first.is_enabled(),
                  "The old file check enabled Restore for a different, unchecked path")
        finally:
            for request in pending:
                request.abort()
            page.unroute(matches, hold)
