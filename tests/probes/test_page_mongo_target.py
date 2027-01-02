"""Check the restore target of a MongoDB backup in the dashboard."""

from pathlib import Path
import subprocess

import pytest

from ..bench import check, docker, name, open_screen, wait
from ..running import host
from .test_page_sqlite_upload import confirm_restore
from .test_page_team_roles import dismiss_release

MONGO = "mongo:7.0.28"
LOGIN = '-u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin'


def _mongo(container, database, script):
    return docker("exec", container, "sh", "-c",
                  f'mongosh --host "$(hostname -i)" {LOGIN} --quiet "$1" --eval "$2"', "sh", database, script).strip()


def _marker(container, database):
    return _mongo(container, database, "const row = db.probe.findOne({_id: 1}); print(row ? row.marker : 'missing')")


def test_PRTE_20(bench, page):
    """Restore a MongoDB backup into the database selected on the page."""
    if bench.php:
        pytest.skip("The PHP page has no field for the MongoDB restore target")
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Create and start MongoDB"
    uuid = bench.api("POST", "databases/mongodb", 201, {
        "project_uuid": project, "environment_uuid": environment, "server_uuid": server,
        "name": name(), "image": MONGO, "mongo_initdb_database": "shop"})["uuid"]
    bench.api("POST", f"databases/{uuid}/start", 200, {})
    wait(lambda: bench.api("GET", f"databases/{uuid}")["status"].startswith("running"), "the running MongoDB", 60)

    def ready():
        try:
            return _mongo(uuid, "admin", "print(db.runCommand({ping: 1}).ok)").endswith("1")
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return False

    wait(ready, "a MongoDB login", 40)
    bench.step = "Save a backup of the database shop, then change its row"
    _mongo(uuid, "shop", "db.probe.insertOne({_id: 1, marker: 'backup'})")
    docker("exec", uuid, "sh", "-c", f"mongodump {LOGIN} --db shop --archive=/tmp/probe.gz --gzip")
    path = Path("/tmp") / (name() + ".gz")
    docker("cp", f"{uuid}:/tmp/probe.gz", str(path))
    path.chmod(0o644)
    _mongo(uuid, "shop", "db.probe.updateOne({_id: 1}, {$set: {marker: 'current'}})")
    check((_marker(uuid, "shop"), _marker(uuid, "copy")) == ("current", "missing"), "Control failed. The first rows are wrong")
    try:
        dismiss_release(bench, page)
        bench.step = "Select another database as the target of the restore"
        open_screen(page, f"/project/{project}/environment/{environment}/database/{uuid}/backups")
        page.get_by_role("button", name="Import backup", exact=True).first.click(timeout=8000)
        dialog = page.get_by_role("dialog").filter(has_text="Backup source", visible=True).first
        dialog.wait_for(timeout=8000)
        target = dialog.get_by_label("Restore into database", exact=True)
        check(target.count() == 1, "Control failed. The page has no field Restore into database")
        target.fill("copy", timeout=3000)
        target.press("Tab")
        page.wait_for_timeout(1500)
        check(target.input_value() == "copy", "Control failed. The page did not keep the target")
        create = dialog.get_by_label("Create the database if it does not exist")
        if create.count():
            create.first.check(timeout=4000, force=True)
        replace = dialog.get_by_label("Replace collections that already exist").first
        replace.check(timeout=4000, force=True)
        bench.step = "Select the backup on the server"
        source = dialog.locator("button").filter(has_text="Upload a").filter(visible=True)
        if source.count():
            source.first.click(timeout=3000)
        dialog.get_by_label("File path on the server").first.fill(str(path), timeout=4000)
        dialog.get_by_role("button", name="Check file", exact=True).click(timeout=4000)
        restore = dialog.get_by_role("button", name="Restore from file", exact=True).filter(visible=True).first
        restore.wait_for(timeout=10000)
        confirm_restore(bench, page, restore)
        bench.step = "Compare the selected database with the other one"
        for _ in range(25):
            rows = _marker(uuid, "shop"), _marker(uuid, "copy")
            if rows != ("current", "missing"):
                break
            page.wait_for_timeout(1000)
        check(rows == ("current", "backup"),
              "The restore ignored the selected database copy and replaced the data in shop"
              if rows == ("backup", "missing") else f"The restore gave other data. shop = {rows[0]}, copy = {rows[1]}")
    finally:
        path.unlink(missing_ok=True)
