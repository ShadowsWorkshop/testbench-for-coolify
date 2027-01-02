"""Check that an uploaded backup can be restored into a SQLite database."""

import bz2
from contextlib import closing
import gzip
import os
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import check, docker, name, open_screen, wait
from ..running import host
from .test_page_team_roles import dismiss_release

SQLITE_IMAGE = "peakimages/sqlite:3.55.0-v0.4.0"
ACTIVE = {"queued", "pending", "running", "in_progress"}


def _payload(compress=gzip.compress):
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("CREATE TABLE probe (marker TEXT NOT NULL); INSERT INTO probe VALUES ('restored')")
        return compress(db.serialize())


def _read(container, file):
    return docker("exec", container, "sqlite3", "/var/lib/sqlite/" + file, "SELECT marker FROM probe").strip()


def _start(bench, files, image=SQLITE_IMAGE):
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Create and start a SQLite database"
    uuid = bench.api("POST", "databases/sqlite", 201, {
        "project_uuid": project, "environment_uuid": environment, "server_uuid": server,
        "name": name(), "image": image, "sqlite_databases": ",".join(files)})["uuid"]
    route = "databases/" + uuid
    bench.api("POST", route + "/start", 200, {})
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running SQLite database", 45)
    bench.step = "Write one row into each SQLite file"
    for file in files:
        docker("exec", uuid, "sqlite3", "-bail", "/var/lib/sqlite/" + file,
               f"CREATE TABLE probe (marker TEXT NOT NULL); INSERT INTO probe VALUES ('{file}')")
        check(_read(uuid, file) == file, "The first SQLite row is missing")
    return route, uuid, f"/project/{project}/environment/{environment}/database/{uuid}"


def _import(bench, route, body):
    job = bench.api("POST", route + "/imports", 202, body)["id"]

    def ended():
        state = bench.api("GET", f"{route}/imports/{job}")
        return None if state["status"] in ACTIVE else state

    result = wait(ended, "the end of the SQLite restore", 35)
    return result["status"], " ".join(str(result.get("output") or "no output").split())[-110:]


def _upload(bench, route, filename, compress=gzip.compress):
    upload = str(uuid4())
    response = bench.http.post(route + "/imports/uploads", data={"upload_id": upload},
                               files={"file": (filename, _payload(compress), "application/octet-stream")})
    check(response.status_code == 201, f"The backup upload returned HTTP {response.status_code}")
    return {"source": "upload", "upload_id": upload}


def confirm_restore(bench, page, restore):
    bench.step = "Open the confirmation of the restore"
    confirm = page.locator('[role="dialog"][aria-label="Restore Database from File?"]').filter(visible=True).last
    for _ in range(3):
        page.wait_for_timeout(1000)
        try:
            restore.click(timeout=4000)
            confirm.wait_for(timeout=3000)
            break
        except BrowserTimeout:
            continue
    check(confirm.count() > 0, "Control failed. The confirmation of the restore did not open")
    bench.step = "Enter the confirmation text and the password"
    confirm.locator('input[type="text"]:not([readonly])').filter(visible=True).first.fill("Confirm Deletion", timeout=3000)
    button = confirm.locator("button").filter(has_text=re.compile(r"^\s*(Continue|Confirm)\s*$"), visible=True).last
    needs_password = button.inner_text().strip() == "Continue"
    button.click(timeout=4000)
    if needs_password:
        confirm.locator('input[type="password"]').filter(visible=True).first.fill(os.environ["BENCH_PASSWORD"], timeout=4000)
        confirm.locator("button").filter(has_text=re.compile(r"^\s*Confirm\s*$"), visible=True).last.click(timeout=4000)


def test_PRTE_13(bench):
    """Restore an uploaded SQLite backup with the API."""
    route, uuid, _ = _start(bench, ["app.db"])
    bench.step = "Restore the same backup from a path on the server"
    path = Path("/tmp") / (name() + ".gz")
    path.write_bytes(_payload())
    path.chmod(0o644)
    try:
        status, output = _import(bench, route, {"source": "server", "path": str(path)})
    finally:
        path.unlink()
    check(status == "finished" and _read(uuid, "app.db") == "restored",
          f"Control failed. The restore from the server path ended as {status}: {output}")
    docker("exec", uuid, "sqlite3", "/var/lib/sqlite/app.db", "UPDATE probe SET marker = 'changed'")
    bench.step = "Upload the backup and restore it"
    status, output = _import(bench, route, _upload(bench, route, "app.db.gz") | {"sqlite_database": "app.db"})
    check(status == "finished", f"The restore of the uploaded backup ended as {status}: {output}")
    check(_read(uuid, "app.db") == "restored", "The database kept its old row")


def test_PRTE_14(bench, page):
    """Restore an uploaded SQLite backup in the dashboard."""
    _, uuid, path = _start(bench, ["app.db"])
    dismiss_release(bench, page)
    bench.step = "Open Import backup"
    open_screen(page, path + "/backups")
    page.get_by_role("button", name="Import backup", exact=True).filter(visible=True).first.click(timeout=8000)
    dialog = page.get_by_role("dialog").filter(has_text="Backup source", visible=True).first
    dialog.wait_for(timeout=8000)
    source = dialog.get_by_role("button", name=re.compile(r"^File\b")).filter(visible=True)
    if source.count():
        source.first.click(timeout=3000)
    bench.step = "Select the backup file and wait for the upload"
    dialog.locator('input[type="file"]').first.set_input_files(
        {"name": "app.db.gz", "mimeType": "application/gzip", "buffer": _payload()})
    restore = dialog.get_by_role("button", name="Restore from file", exact=True).filter(visible=True).first
    restore.wait_for(timeout=15000)
    page.wait_for_load_state("networkidle", timeout=10000)
    confirm_restore(bench, page, restore)
    bench.step = "Read the restore output and the database row"
    refused = page.get_by_text(re.compile("Permission denied")).filter(visible=True)
    for _ in range(25):
        if refused.count() or _read(uuid, "app.db") == "restored":
            break
        page.wait_for_timeout(1000)
    check(not refused.count(), "The dashboard shows Permission denied for the uploaded backup")
    check(_read(uuid, "app.db") == "restored", "The database kept its old row and the page shows no reason")


def test_PRTE_15(bench):
    """Restore an uploaded backup into the SQLite file named in the backup."""
    route, uuid, _ = _start(bench, ["first.db", "second.db"])
    bench.step = "Make uploaded backups readable in the container, so that the restore can run"
    docker("exec", "-d", "-u", "0", uuid, "timeout", "60", "sh", "-c",
           "while true; do chmod a+r /tmp/restore_* 2>/dev/null; done")
    bench.step = "Restore a backup that is named for the second file"
    status, output = _import(bench, route, _upload(bench, route, "sqlite-backup-second.db-1767350000.gz"))
    check(status == "finished", f"Control failed. The restore ended as {status}: {output}")
    rows = _read(uuid, "first.db"), _read(uuid, "second.db")
    check(rows == ("first.db", "restored"), "The restore replaced the first file, not the file named in the backup"
          if rows == ("restored", "second.db") else "The restore changed other files than expected")


def test_PRTE_16(bench):
    """Restore an uploaded bzip2 backup into the SQLite file named in the backup."""
    route, uuid, _ = _start(bench, ["first.db", "second.db"])
    bench.step = "Restore a bzip2 backup into a selected file"
    body = _upload(bench, route, "sqlite-backup-second.db-1767350000.bz2", bz2.compress)
    status, output = _import(bench, route, body | {"sqlite_database": "second.db"})
    check(status == "finished", f"Control failed. The restore ended as {status}: {output}")
    rows = _read(uuid, "first.db"), _read(uuid, "second.db")
    check(rows == ("first.db", "restored"), "Control failed. The selected file was not restored")
    docker("exec", uuid, "sqlite3", "/var/lib/sqlite/second.db", "UPDATE probe SET marker = 'second.db'")
    bench.step = "Restore the same backup without a selected file"
    status, output = _import(bench, route, _upload(bench, route, "sqlite-backup-second.db-1767350000.bz2", bz2.compress))
    check(status == "finished", f"Control failed. The second restore ended as {status}: {output}")
    rows = _read(uuid, "first.db"), _read(uuid, "second.db")
    check(rows == ("first.db", "restored"), "The restore replaced the first file, not the file named in the backup"
          if rows == ("restored", "second.db") else "The restore changed other files than expected")
