"""Backup and recovery on a disposable server. Coolify imports database backups.
For volumes the user unpacks the archive manually before starting the resource.
"""

import datetime
import time
from pathlib import PurePosixPath

from ..bench import check, docker, name, wait
from ..deployment import containers
from ..running import redeploy, service
from ..workloads import healthy
from . import test_running_backups as db
from . import test_storage_backups as storage
from . import test_volume_restore as volumes
from .test_copies import _mv_separate_volumes, _mv_volume_at


PG = "postgresql"


def _dump(rows, database):
    prefix = f"pg-dump-{database}-"
    matches = [row for row in rows if PurePosixPath(db._path(row, "databases")).name.startswith(prefix)]
    check(len(matches) == 1, "The selected database does not have exactly one backup")
    return db._backup_file(matches[0])


def test_PRSJ_20(bench):
    """Keep one usable backup each for PostgreSQL databases named 0 and orders."""
    route, server = db._db(bench, postgres_db="orders")
    bench.step = "Create two databases and save different rows"
    db._query(server, PG, 'CREATE DATABASE "0"')
    db._write_row(server, PG, "0", "first")
    db._write_row(server, PG, "orders")
    schedule = db._schedule(bench, route, databases_to_backup="0,orders",
                            database_backup_retention_amount_locally=0)
    first = db._successful(bench, schedule, count=2)
    old_paths = [_dump(first, database) for database in ("0", "orders")]
    old_ids = {row["uuid"] for row in first}

    bench.step = "Change both rows and keep one backup per selected database"
    db._query(server, PG, "UPDATE probe_data SET marker = 'second'", "0")
    db._change_row(server, PG, "orders")
    time.sleep(5)  # The job releases its lock after it reports success.
    bench.api("PATCH", schedule, 200, {"backup_now": True, "database_backup_retention_amount_locally": 1})

    def cleaned():
        rows = db._executions(bench, schedule)
        check(not any(row["status"] == "failed" for row in rows), "A second backup failed")
        if old_ids.isdisjoint(row["uuid"] for row in rows) and all(row["status"] == "success" for row in rows):
            return rows
        return None

    bench.step = "Check both new files after Coolify removes the old backups"
    latest = wait(cleaned, "the old backup records to expire", 60)
    check(not any(db._file_exists(path) for path in old_paths), "An expired backup file remains")
    orders = _dump(latest, "orders")
    directory = str(PurePosixPath(old_paths[0]).parent)
    files = db._host_output("find", directory, "-maxdepth", "1", "-type", "f", "-name", "pg-dump-0-*.dmp")
    check(files, "Cleanup deleted the last backup file of database 0")
    check(len(files.splitlines()) == 1, "Cleanup kept extra backup files for database 0")
    check(len(latest) == 2, "Cleanup kept the file for database 0 but lost its backup record")
    _dump(latest, "0")

    bench.step = "Empty orders and leave the other database in use"
    db._query(server, PG, "DELETE FROM probe_data", "orders")
    db._restore(bench, route, orders, replace_existing=True)
    bench.step = "Read the latest orders row and the untouched row in database 0"
    healthy(server)
    check(db._query(server, PG, db.READ, "orders") == db.AFTER, "The latest orders row was not restored")
    check(db._query(server, PG, db.READ, "0") == "second", "Restoring orders changed database 0")


def test_PRSJ_21(bench):
    """Restore one selected database in a second PostgreSQL resource and continue numbering rows."""
    route, source = db._db(bench, postgres_db="accounts", postgres_user="writer")
    bench.step = "Put different data in accounts and sales"
    db._write_row(source, PG)
    db._query(source, PG, "CREATE DATABASE sales")
    db._query(source, PG, """
        CREATE TABLE invoices (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, note text, receipt bytea);
        INSERT INTO invoices (note, receipt) VALUES
            (NULL, NULL), ('', ''), (E'  März\\nO''Brien $  ', decode('00ff01', 'hex'));
    """, "sales")
    read = "SELECT json_agg(i ORDER BY id)::text FROM invoices i"
    original = db._query(source, PG, read, "sales")
    schedule = db._schedule(bench, route, databases_to_backup="accounts,sales")
    rows = db._successful(bench, schedule, count=2)
    _dump(rows, "accounts")
    path = _dump(rows, "sales")
    bench.step = "Change the live sales database after the backup"
    db._query(source, PG, "UPDATE invoices SET note = 'changed' WHERE id = 3", "sales")
    changed = db._query(source, PG, read, "sales")
    check(changed != original, "The live data did not change")

    target_route, target = db._db(bench, postgres_db="recovery", postgres_user="reader")
    db._restore(bench, target_route, path)
    bench.step = "Compare all values and insert a new invoice in the restored database"
    healthy(target)
    check(db._query(target, PG, read) == original, "The restored text, binary or NULL values changed")
    check(db._query(target, PG, "SELECT to_regclass('public.probe_data') IS NULL") == "t",
          "The other database was also restored")
    check(db._query(target, PG, "INSERT INTO invoices DEFAULT VALUES RETURNING id") == "4",
          "The next invoice number changed")
    bench.step = "Check that the original databases still have their current data"
    healthy(source)
    check(db._query(source, PG, read, "sales") == changed, "Recovery rolled back the live sales database")
    check(db._query(source, PG, db.READ) == db.BEFORE, "Recovery changed accounts")


def test_PRSJ_22(bench):
    """Restore an expired local backup from S3 and keep the newest S3 copy under a small size limit."""
    store, bucket = storage._valid_storage(bench)
    route, server = db._db(bench)
    bench.step = "Save a row and enough data to exceed a small storage limit"
    db._write_row(server, PG)
    db._query(server, PG, "CREATE TABLE payload AS SELECT i, md5(i::text) AS data "
              "FROM generate_series(1, 20000) AS i")
    schedule = db._schedule(bench, route, save_s3=True, s3_storage_uuid=store,
                            database_backup_retention_amount_locally=0, database_backup_retention_amount_s3=0,
                            database_backup_retention_days_locally=1, database_backup_retention_days_s3=7)
    [first] = db._successful(bench, schedule)
    old = db._backup_file(first)
    key = old.lstrip("/")
    bench.step = "Give the first backup an age of three days and change the live data"
    wait(lambda: storage._keys(bucket) == [key], "the first S3 copy", 30)
    aged = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=3)
    db._backdate(first["uuid"], aged.strftime("%Y-%m-%d %H:%M:%S"))
    db._change_row(server, PG)
    db._query(server, PG, "DELETE FROM payload WHERE i > 12000")
    check(db._query(server, PG, "SELECT count(*) FROM payload") == "12000", "The live row count did not change")
    second = db._run_again(bench, schedule, first)
    recent = db._backup_file(second)
    bench.step = "Check the one-day local and seven-day S3 limits"
    wait(lambda: not db._file_exists(old), "the older local file to expire", 30)
    check(storage._keys(bucket) == sorted([key, recent.lstrip("/")]), "S3 did not keep both recent backups")
    check(db._file_exists(recent), "The latest local backup is missing")
    db._restore(bench, route, key, source="s3", s3_storage_uuid=store, replace_existing=True)
    bench.step = "Read the older row and check every restored payload value"
    healthy(server)
    check(db._query(server, PG, db.READ) == db.BEFORE, "The S3 import did not recover the earlier row")
    complete = """SELECT count(*) = 20000 AND count(DISTINCT i) = 20000
        AND bool_and(i BETWEEN 1 AND 20000 AND data IS NOT DISTINCT FROM md5(i::text)) FROM payload"""
    check(db._query(server, PG, complete) == "t", "The S3 import did not recover the complete table")

    bench.step = "Set an S3 limit below the size of either older backup and run a third backup"
    limit = round(min(first["size"], second["size"]) / (2 * 1024 ** 3), 7)
    check(0 < limit * 1024 ** 3 < min(first["size"], second["size"]), "The size limit is unsuitable")
    bench.api("PATCH", schedule, 200, {"backup_now": True, "database_backup_retention_max_storage_s3": limit})
    [third] = db._successful(bench, schedule, previous=(first["uuid"], second["uuid"]))
    latest = db._backup_file(third)
    bench.step = "Check that S3 kept the full newest file and local storage kept both recent files"
    check(third["size"] > limit * 1024 ** 3, "The new backup did not exceed the S3 limit")
    wait(lambda: storage._keys(bucket) == [latest.lstrip("/")], "only the newest backup on S3", 30)
    check(db._file_exists(recent), "S3 cleanup removed a recent local file")
    check(storage._object(bucket, latest) == db._host_output("cat", "--", latest),
          "The newest S3 file differs from the local backup")
    healthy(server)


def _save_volume(bench, schedule):
    row = volumes._execution(bench, schedule, volumes._start(bench, schedule))
    check(row["status"] == "success", "The volume backup failed")
    db._backup_file(row, "volumes")
    return row


def _unpack(bench, row, volume):
    # Only the test volume and its read-only archive are mounted in the helper.
    bench.step = "Manually unpack the Coolify archive into the empty Docker volume"
    path = volumes._archive_path(row["filename"])
    docker("run", "--rm", "--network", "none",
           "--mount", f"type=volume,source={volume},target=/restore",
           "--mount", f"type=bind,source={path},target=/backup.tar.gz,readonly",
           volumes.IDLE, "python", "-c", """
from pathlib import Path
import tarfile

target = Path('/restore')
if any(target.iterdir()):
    raise ValueError('The target volume is not empty')
with tarfile.open('/backup.tar.gz', 'r:gz') as archive:
    archive.extractall(target, numeric_owner=True, filter='tar')
""")


def _responds(row):
    wait(lambda: volumes._exec_text(row["Id"], "redis-cli", "PING") == "PONG", "a Redis reply", 30)


def _recover_app(bench, route, saved, volume):
    bench.step = "Stop the application and keep its volumes"
    bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
    wait(lambda: not containers(route.split("/")[1]) and bench.api("GET", route)["status"].startswith("exited"),
         "the application to stop", 60)
    _unpack(bench, saved, volume)
    current = redeploy(bench, route)
    _responds(current)
    return current


def _files(row):
    return db._exec(row["Id"], "sh", "-ec", """
        cd /probe
        find . -exec stat -c '%n %a %u %g %h' {} \\; | sort
        cd 'Büro files'
        test "$(stat -c %i 'März report')" = "$(stat -c %i hard)"
        readlink latest
        sha256sum 'März report' .hidden
    """)


def test_PRSJ_23(bench):
    """Manually restore an application volume and compare names, data, owners, modes and links."""
    route, app = volumes._app(bench)
    volume = _mv_volume_at(app, "/probe")
    check(volume, "The application has no named volume at the selected path")
    bench.step = "Write a file with two links, an empty folder and a hidden file"
    db._exec(app["Id"], "sh", "-ec", r"""
        mkdir -p '/probe/Büro files/empty'
        cd '/probe/Büro files'
        printf '  März\n\000end  ' > 'März report'
        touch .hidden
        chown -R 1234:2345 .
        chmod 751 empty
        chmod 640 'März report'
        ln 'März report' hard
        ln -s 'März report' latest
        printf untouched > /other/marker
    """)
    original = _files(app)
    schedule = volumes._schedule(bench, route, "/probe", stop=True)
    saved = _save_volume(bench, schedule)
    volumes._restarted(bench, app)
    _responds(app)
    bench.step = "Change the files and clear just the saved folder before recovery"
    db._exec(app["Id"], "sh", "-ec", "cd '/probe/Büro files' && printf changed > hard && touch extra")
    check(_files(app) != original, "The application files did not change")
    db._exec(app["Id"], "rm", "-r", "/probe/Büro files")
    current = _recover_app(bench, route, saved, volume)
    bench.step = "Read both volumes through the running application after recovery"
    check(_mv_volume_at(current, "/probe") == volume, "The application started with a different volume")
    check(_files(current) == original, "The restored tree, contents, owners, modes or links changed")
    check(db._exec(current["Id"], "cat", "/other/marker") == "untouched", "The other volume changed")


def _cache(bench, volume):
    route, [cache] = service(bench, f"""services:
  cache:
    image: {volumes.REDIS}
    volumes:
      - saved:/data
volumes:
  saved:
    name: {volume}
    external: true
""", "cache")
    check(_mv_volume_at(cache, "/data") == volume, "Redis did not mount the selected volume")
    _responds(cache)
    return route, cache


def _save_key(cache, value):
    check(db._exec(cache["Id"], "redis-cli", "SET", "order", value) == "OK", "Redis refused the write")
    check(db._exec(cache["Id"], "redis-cli", "SAVE") == "OK", "Redis did not save the data to disk")


def test_PRSJ_24(bench):
    """Manually restore a Redis service volume into a second service and read both versions."""
    bench.step = "Create two empty volumes for separate Redis services"
    source, target = name(), name()
    for volume in (source, target):
        docker("volume", "create", volume)
    route, live = _cache(bench, source)
    bench.step = "Save an order in the source service"
    _save_key(live, "original")
    schedule = volumes._schedule(bench, route, "/data", stop=True)
    saved = _save_volume(bench, schedule)
    volumes._restarted(bench, live)
    _responds(live)
    bench.step = "Change the order on the original service after the backup"
    _save_key(live, "changed")
    _unpack(bench, saved, target)
    _, restored = _cache(bench, target)
    bench.step = "Read the saved order from the second service and check that writes stay separate"
    _mv_separate_volumes(live, restored, "/data")
    check(db._exec(restored["Id"], "redis-cli", "GET", "order") == "original",
          "The second service did not load the saved order")
    _save_key(restored, "recovered")
    _responds(live)
    check(db._exec(live["Id"], "redis-cli", "GET", "order") == "changed",
          "A write in the restored service changed the live data")


def test_PRSJ_25(bench):
    """Manually restore a backup from the same schedule after changing the volume name and mount path."""
    route, app = volumes._app(bench)
    bench.step = "Back up a small file with a local size limit"
    db._exec(app["Id"], "sh", "-ec", "printf old > /probe/old")
    schedule = storage._volume(bench, route, "/probe")
    limit = 0.001
    config = bench.api("PUT", schedule, 201, {
        "frequency": db.FREQUENCY, "enabled": False, "save_s3": False,
        "retention_amount_locally": 0, "retention_max_storage_locally": limit,
    })
    first = _save_volume(bench, schedule)
    with volumes._archive(first) as archive:
        check("old" in volumes._members(archive), "The first archive is missing the original file")

    bench.step = "Change the storage name and mount path and deploy again"
    bench.api("PATCH", route + "/storages", 200, {
        "type": "persistent", "uuid": config["storage_uuid"], "name": name(), "mount_path": "/moved",
    })
    moved = redeploy(bench, route)
    volume = _mv_volume_at(moved, "/moved")
    check(volume and volume != _mv_volume_at(app, "/probe"), "The deployment did not use the new volume")
    check(storage._volume(bench, route, "/moved") == schedule, "Changing the mount replaced the storage record")
    bench.step = "Write a file larger than the limit and run the existing schedule"
    db._exec(moved["Id"], "dd", "if=/dev/urandom", "of=/moved/new", "bs=1M", "count=2")
    original = db._exec(moved["Id"], "sha256sum", "/moved/new")
    latest = _save_volume(bench, schedule)
    bench.step = "Check the archive source and the local storage limit"
    with volumes._archive(latest) as archive:
        entries = volumes._members(archive)
        check("new" in entries and "old" not in entries, "The schedule still backed up the old volume")
    check(first["size"] < limit * 1024 ** 3 < latest["size"], "The two backups did not span the size limit")
    wait(lambda: not db._file_exists(first["filename"]) and
         [row["uuid"] for row in volumes._history(bench, schedule)] == [latest["uuid"]],
         "cleanup to keep only the latest archive", 30)
    db._backup_file(latest, "volumes")
    bench.step = "Remove the new file and recover the application from the remaining archive"
    db._exec(moved["Id"], "rm", "/moved/new")
    recovered = _recover_app(bench, route, latest, volume)
    bench.step = "Read the complete file at the new mount after recovery"
    check(db._exec(recovered["Id"], "sha256sum", "/moved/new") == original,
          "The file on the new volume did not match the backup")
