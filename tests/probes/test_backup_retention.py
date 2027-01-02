"""Compare local volume backup records, archive files and retention results."""

import posixpath
import re
import time
from contextlib import contextmanager

from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import CheckFailed, check, wait
from .test_image_reports import quoted, row_id, sql
from .test_page_lists_errors import project_resources
from .test_page_team_roles import dismiss_release
from .test_running_backups import _backup_file, _file_exists, _host_output


@contextmanager
def directory_schedule(bench, app_route, source, mount, *, keep=0):
    storages = app_route + "/storages"
    storage = bench.api("POST", storages, 201, {
        "type": "file", "is_directory": True, "fs_path": source, "mount_path": mount,
    })["uuid"]
    endpoint = f"{storages}/{storage}/backups"
    configured = bench.api("PUT", endpoint, 201, {
        "frequency": "0 1 * * *", "enabled": False, "save_s3": False,
        "disable_local_backup": False, "retention_amount_locally": keep,
        "retention_days_locally": 0, "retention_max_storage_locally": 0,
    })
    try:
        check(configured["retention_amount_locally"] == keep, "The schedule saved a different keep count")
        yield endpoint, configured["uuid"]
    finally:
        def removed():
            status = bench.http.delete(endpoint).status_code
            check(status in (200, 409), f"Fixture schedule deletion returned HTTP {status}")
            return status == 200

        wait(removed, "fixture schedule deletion after the backup worker releases it", 7)
        bench.api("GET", endpoint, 404)


def execution_rows(bench, endpoint):
    return bench.api("GET", endpoint + "/executions")["executions"] or []


def run_backup(bench, endpoint):
    run = bench.api("POST", endpoint + "/run", 200, {})["execution_uuid"]

    def finished():
        return next((row for row in execution_rows(bench, endpoint)
                     if row["uuid"] == run and row["status"] in ("success", "failed")), None)

    return wait(finished, "the local backup to finish", 16)


def saved_archive(row):
    check(row["status"] == "success", "The control backup was recorded as failed")
    return _backup_file(row, "volumes")


@contextmanager
def source_directories(bench, *, long=False):
    with project_resources(bench) as (_, app):
        route, screen = app()
        root = "/data/coolify/applications/" + route.rsplit("/", 1)[-1] + "/backup-probe"
        short = root + "/data"
        nested = root + "/" + "/".join(("release" + "a" * 86, "region" + "b" * 86, "dataset" + "c" * 86))
        try:
            paths = [short, nested] if long else [short]
            _host_output("mkdir", "-p", "--", *paths)
            for path in paths:
                _host_output("touch", "--", path + "/marker")
            yield route, screen, short, nested
        finally:
            _host_output("rm", "-rf", "--", root)


def test_PRFP_92(bench):
    """Make a local backup of a mounted directory with a long nested path."""
    with source_directories(bench, long=True) as (app, _, short, nested):
        bench.step = "Back up a short directory on the same application"
        with directory_schedule(bench, app, short, "/short") as (control, _):
            original = saved_archive(run_backup(bench, control))
            bench.step = "Back up a valid nested directory with a long source path"
            with directory_schedule(bench, app, nested, "/nested") as (schedule, _):
                row = run_backup(bench, schedule)
                message = row.get("message") or ""
                reason = "filename too long" if "file name too long" in message.lower() else "no filename length error reported"
                filename = row.get("filename") or ""
                if row["status"] == "failed" and filename.startswith("/data/coolify/backups/volumes/"):
                    limit = int(_host_output("getconf", "NAME_MAX", posixpath.dirname(original)))
                    if len(posixpath.basename(filename).encode()) > limit:
                        # No file can exist under this name. Clear the stale fixture path so the
                        # schedule can delete its failed execution without trying that name again.
                        sql("UPDATE scheduled_volume_backup_executions "
                            "SET filename = NULL, local_storage_deleted = TRUE "
                            f"WHERE uuid = {quoted(row['uuid'])} AND status = 'failed'")
                check(row["status"] == "success",
                      f"The short directory produced an archive, but the nested directory backup failed ({reason})")
                _backup_file(row, "volumes")
                check(_file_exists(original), "Backing up the nested directory removed the control archive")


def test_PRFP_93(bench):
    """Report when the server cannot apply the local backup keep count."""
    with source_directories(bench) as (app, _, short, _):
        with directory_schedule(bench, app, short, "/data", keep=1) as (schedule, _):
            bench.step = "Save a local backup and verify that its file exists"
            first = run_backup(bench, schedule)
            old_path = saved_archive(first)
            # A file bind mount still permits reads, but Linux refuses to unlink it.
            _host_output("mount", "--bind", old_path, old_path)
            try:
                time.sleep(5)
                bench.step = "Make another backup while the server cannot remove the old archive"
                latest = run_backup(bench, schedule)
                new_path = saved_archive(latest)
                check(new_path != old_path, "Both executions point to the same archive")
                time.sleep(3)
                rows = {row["uuid"]: row for row in execution_rows(bench, schedule)}
                if _file_exists(old_path):
                    check(first["uuid"] in rows and not rows[first["uuid"]]["local_storage_deleted"],
                          "The old archive still exists, but its record is gone or says Local deleted")
                    message = rows[latest["uuid"]].get("message") or ""
                    check(re.search(r"retention|cleanup|(?:delet|remov).*backup", message, re.I) is not None,
                          "Coolify reports success without a retention warning and both local archives still exist with a keep count of one")
                else:
                    check(first["uuid"] not in rows, "The old backup file is gone but its history entry remains")
            finally:
                _host_output("umount", "--", old_path)


def test_PRFP_94(bench, page):
    """Stop offering the older local archive when its file is gone."""
    dismiss_release(bench, page)
    with source_directories(bench) as (app, screen, short, _):
        with directory_schedule(bench, app, short, "/data") as (schedule, uuid):
            bench.step = "Make two local backups and confirm both files and download controls"
            first = run_backup(bench, schedule)
            older = saved_archive(first)
            time.sleep(5)
            newer = saved_archive(run_backup(bench, schedule))
            check(older != newer, "The two backups did not produce different archives")
            url = f"{screen}/backups/{uuid}/executions"
            execution_id = row_id("scheduled_volume_backup_executions", first["uuid"])
            archive_url = f"/download/volume-backup/{execution_id}"
            download = page.get_by_role("button", name="Download backup", exact=True).filter(visible=True)

            def request_archive():
                try:
                    return page.request.get(archive_url, timeout=5000)
                except BrowserTimeout:
                    raise CheckFailed("The older local archive download did not respond within 5 seconds") from None

            def open_history():
                try:
                    response = page.goto(url, timeout=10000)
                except BrowserTimeout:
                    raise CheckFailed("The backup executions page did not open within 10 seconds") from None
                check(response is not None and response.ok, "The backup executions page did not open")

            open_history()
            wait(lambda: download.count() == 2, "two available local backup downloads", 6)
            control = request_archive()
            check(control.status == 200 and control.body().startswith(b"\x1f\x8b"),
                  f"The older control archive did not download as gzip (HTTP {control.status})")
            held = older + ".held"
            bench.step = "Move the older archive off its recorded path and reopen history"
            _host_output("mv", "--", older, held)
            try:
                check(not _file_exists(older) and _file_exists(newer),
                      "The move did not remove only the older archive from its recorded location")
                open_history()
                wait(lambda: download.count() > 0, "the remaining local backup download", 6)
                missing = request_archive().status
                check(missing == 404, f"The missing older archive download returned HTTP {missing}")
                visible = download.count()
                check(visible == 1,
                      f"The dashboard offers {visible} local downloads, but the older download returns HTTP 404")
            finally:
                _host_output("mv", "--", held, older)
