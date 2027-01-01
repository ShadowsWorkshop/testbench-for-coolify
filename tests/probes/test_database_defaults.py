"""Check which data a database backup can actually recover.

Source predictions for PHP v4.8.0-rc.2 and Go origin/laravel-go, before a run.
PHP paths start in app/ and Go paths in backend/internal/ unless shown in full.
The selection help is in resources/views/livewire/project/database/backup-edit/
general.blade.php:73-88 and backend/handlers/web/backups/database.go:400-415.

PRSJ-58 and PRSJ-59. Select sales in the environment before first start.
An empty backup selection should recover sales. The job can save archive
instead and the restore can put its rows into sales.
PHP Actions/Database/StartMysql.php:270-272, StartMariadb.php:258-260,
Jobs/DatabaseBackupJob.php:303-306, Support/DatabaseImport/
DatabaseImportCommandBuilder.php:460-463,504-508.
Go dbstart/engines.go:201,216, jobs/backups/database.go:351-363,
databaseimport/scripts/mysql.sh:18-26.

PRSJ-60. Leave POSTGRES_DB empty in a service. Expect the same shop backup
as when shop is selected by name. Both jobs can lose the fallback to the
login name and fail before they add a history row. Restore has the fallback.
PHP Jobs/DatabaseBackupJob.php:207-217,298-300,361-367,488 and
Support/DatabaseImport/DatabaseImportCommandBuilder.php:397-400.
Go jobs/backups/database.go:351-363,468-472,633-646 and
databaseimport/commands.go:79.

PRSJ-61. Recover the selected collections from two MongoDB 7 databases.
The page uses a pipe between databases. The API describes a comma list.
The latter can produce one dump of a non-existent database.
PHP Http/Controllers/Api/DatabasesController.php:1114,1383,
bootstrap/helpers/shared.php:524-553, Jobs/DatabaseBackupJob.php:692-723,747-748.
Go databases/backups.go:16-28, jobs/backups/database.go:371-376 and
jobs/backups/database_commands.go:228-245.

PRSJ-62. Keep two successes per database after one failure. All four files
fit once the oldest logs backup is removed. Both size checks still count
that large file and can remove a second, smaller sales backup as well.
The page describes two limits. It leaves their order open.
PHP bootstrap/helpers/databases.php:503-505,529-537,551-567.
Go jobs/backups/retention.go:60-67,84-93,201-215.

PRSJ-63. After a normal stop and start, expect the default ClickHouse
backup to include the table in CLICKHOUSE_DB. The volume should keep it
but the job can select default instead.
PHP Models/StandaloneClickhouse.php:109-112, Actions/Database/
StartClickhouse.php:189-191, Jobs/DatabaseBackupJob.php:307-308,431-442,
Support/ClickhouseBackupCommand.php:18-25.
Go apiwrite/hooks_standalone_databases.go:22, dbstart/engines.go:294,
jobs/backups/database.go:351-363, jobs/backups/database_commands.go:258-265.
"""
import io
from pathlib import PurePosixPath
import re
import time
import zipfile

from ..bench import CheckFailed, check, name, wait
from ..running import inspect
from . import test_import_restore as imports
from . import test_running_backups as db
from . import test_running_engines as engines
from . import test_schedules as schedules
from . import test_service_databases as parts

PG = "postgresql"


def _restore(bench, route, path):
    status = imports._import(bench, route, path, replace_existing=True)
    return status if status in ("finished", "failed", "error", "cancelled", "killed") else "other"


def _default_backup(bench, route):
    # Creating a schedule can prefill the stored name. Clear it like the edit page.
    schedule = schedules._backup(bench, route, enabled=False)
    bench.step = "Clear the database selection and run the backup"
    bench.api("PATCH", schedule, 200, {"databases_to_backup": None, "backup_now": True})
    return schedule


def _marker(container, engine, target):
    try:
        value = db._query(container, engine, db.READ, target)
    except CheckFailed:
        return "unreadable"
    return {"sales": "sales", "archive": "archive", "shop": "shop", "postgres": "postgres",
            db.AFTER: "changed", "": "missing"}.get(value, "other")


def _recorded_name(row):
    # The executions API omits database_name. On a failed backup there is no filename either.
    uuid = row["uuid"]
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", uuid), "Invalid backup execution ID")
    target = parts._sql(f"SELECT database_name FROM scheduled_database_backup_executions WHERE uuid = '{uuid}'")
    return target if target in ("sales", "archive", "default") else "other"


def _sql_default(bench, engine):
    fields = {engine + "_database": "archive", engine + "_user": "shopuser"}
    route, container = engines._create(bench, engine, **fields)
    bench.step = "Set the initial database to sales before first start"
    bench.api("POST", route + "/envs", 201, {"key": engine.upper() + "_DATABASE", "value": "sales"})
    bench.api("POST", route + "/start", 200, {})
    db._sql_ready(container, engine)
    check(db._query(container, engine, "SELECT DATABASE()") == "sales",
          "The container did not initialize sales as the active database")
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running database status", 60)
    bench.step = "Create the same table with different rows in sales and archive"
    db._query(container, engine, "CREATE DATABASE IF NOT EXISTS archive")
    for target in ("sales", "archive"):
        db._write_row(container, engine, target, marker=target)
    [row] = _finished(bench, _default_backup(bench, route), 1)
    if row["status"] != "success":
        raise CheckFailed(f"Active database sales, backup for {_recorded_name(row)} {row['status']}")
    path = db._backup_file(row)
    saved = next((target for target in ("sales", "archive")
                  if PurePosixPath(path).name.startswith(f"{engine}-dump-{target}-")), "other")
    bench.step = "Change the active row and import the default backup"
    db._change_row(container, engine, "sales")
    status = _restore(bench, route, path)
    bench.step = "Check both tables after the import"
    sales = _marker(container, engine, "sales")
    archive = _marker(container, engine, "archive")
    check(status == "finished" and sales == "sales" and archive == "archive",
          f"Active database sales, dump for {saved}, import {status}, sales contains {sales}, archive contains {archive}")


def test_PRSJ_58(bench):
    """Recover the active MySQL database when MYSQL_DATABASE sets its name."""
    _sql_default(bench, "mysql")


def test_PRSJ_59(bench):
    """Recover the active MariaDB database when MARIADB_DATABASE sets its name."""
    _sql_default(bench, "mariadb")


def _service_backups(bench, uuid):
    # Like test_service_databases._scheduled, use the page's schedule rows.
    # There is no API to create them. Make both visible in the same scheduler tick.
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", uuid), "Invalid service database ID")
    default, explicit = name(), name()
    ids = f"('{default}', '{explicit}')"
    bench.step = "Schedule a default backup and a backup of shop by name"
    parts._sql(
        "INSERT INTO scheduled_database_backups (uuid, enabled, frequency, database_type, database_id, team_id, "
        "save_s3, dump_all, databases_to_backup, created_at, updated_at) "
        "SELECT c.schedule, TRUE, '* * * * *', 'App\\Models\\ServiceDatabase', d.id, p.team_id, FALSE, FALSE, "
        "c.selection, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP FROM service_databases d "
        "JOIN services s ON s.id = d.service_id JOIN environments e ON e.id = s.environment_id "
        "JOIN projects p ON p.id = e.project_id "
        f"CROSS JOIN (SELECT '{default}' AS schedule, NULL AS selection UNION ALL SELECT '{explicit}', 'shop') c "
        f"WHERE d.uuid = '{uuid}' RETURNING uuid")

    def settled():
        return parts._sql(
            "SELECT count(*) FROM scheduled_database_backups b JOIN scheduled_job_states s "
            "ON s.schedule_key = 'scheduled-backup:' || b.id "
            f"WHERE b.uuid IN {ids} AND s.last_scheduled_for IS NOT NULL AND NOT EXISTS "
            "(SELECT 1 FROM scheduled_job_deliveries j WHERE j.schedule_key = s.schedule_key "
            "AND j.status IN ('pending', 'enqueued', 'claimed'))") == "2"

    try:
        bench.step = "Wait for both service schedules to run and their jobs to end"
        wait(settled, "both service backup jobs to settle", 100)
    finally:
        parts._sql(f"UPDATE scheduled_database_backups SET enabled = FALSE WHERE uuid IN {ids} RETURNING uuid")

    def result(schedule):
        row = parts._sql(
            "SELECT x.status, COALESCE(x.database_name, ''), COALESCE(x.filename, '') "
            "FROM scheduled_database_backup_executions x JOIN scheduled_database_backups b "
            f"ON b.id = x.scheduled_database_backup_id WHERE b.uuid = '{schedule}' ORDER BY x.id LIMIT 1")
        if not row:
            return "no history row", None
        status, target, path = row.split("|", 2)
        if status != "success":
            return (status if status in ("failed", "running", "skipped") else "other"), None
        if not path or not db._file_exists(db._path({"filename": path}, "databases")):
            return "success without a file", None
        return "success for " + (target if target in ("shop", "postgres") else "other"), path

    return result(default), result(explicit)


def test_PRSJ_60(bench):
    """Recover the PostgreSQL service database named after its user when POSTGRES_DB is empty."""
    route, uuid, container = parts._started(bench, parts.POSTGRES, [
        f"POSTGRES_PASSWORD={parts.PASSWORD}", "POSTGRES_USER=shop", "POSTGRES_DB="])
    bench.step = "Verify that PostgreSQL created shop when the optional database name was empty"
    parts._answers(container, 'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U shop -d shop -c "SELECT 1"',
                   "the shop database to accept queries")
    env = inspect(container)["Config"]["Env"]
    check("POSTGRES_DB=" in env, "The service did not pass the empty POSTGRES_DB to its container")
    for target in ("shop", "postgres"):
        db._write_row(container, PG, target, marker=target)
    parts._running(bench, route)
    (default, path), (explicit, control) = _service_backups(bench, uuid)
    check(control and explicit == "success for shop", f"Backup by name gave {explicit}, default gave {default}")
    bench.step = "Change shop and restore the default file or the named backup if the default file is missing"
    db._change_row(container, PG, "shop")
    status = _restore(bench, route, path or control)
    bench.step = "Compare both service databases after restore"
    shop = _marker(container, PG, "shop")
    postgres = _marker(container, PG, "postgres")
    source = "default" if path else "named"
    check(default == explicit == "success for shop" and status == "finished" and shop == "shop"
          and postgres == "postgres",
          f"Empty POSTGRES_DB, backup by name {explicit}, default {default}, {source} import {status}, "
          f"shop contains {shop}, postgres contains {postgres}")


def _finished(bench, schedule, count, previous=()):
    bench.step = "Wait for the requested backup results"

    def ended():
        rows = [r for r in db._executions(bench, schedule) if r["uuid"] not in previous]
        if len(rows) >= count and all(r["status"] in ("success", "failed", "skipped") for r in rows):
            return rows
        return None

    return wait(ended, "completed backup records", 60)


def _documents(container, set_revision=None):
    # Read the six revisions in a fixed order.
    change = "" if set_revision is None else (
        "collection.replaceOne({_id: 1}, {_id: 1, revision: " + str(set_revision) + "}, {upsert: true});")
    result = db._mongo(container, "shop", """
        const revisions = [];
        for (const database of ['shop', 'accounts']) {
            for (const name of ['orders', 'cache', 'history']) {
                const collection = db.getSiblingDB(database).getCollection(name);
                """ + change + """
                revisions.push(collection.findOne({_id: 1})?.revision ?? 0);
            }
        }
        print(revisions.join(''));
    """)
    check(re.fullmatch("[012]{6}", result), "Could not read the six MongoDB revisions")
    if set_revision is not None:
        check(result == str(set_revision) * 6, "The six MongoDB writes did not persist")
    return result


def _recovered(revisions):
    names = ("orders", "cache", "history")
    restored = [",".join(label for label, rev in zip(names, group) if rev == "1") or "none"
                for group in (revisions[:3], revisions[3:])]
    return f"shop restored {restored[0]}, accounts restored {restored[1]}, missing {revisions.count('0')}"


def test_PRSJ_61(bench):
    """Recover both MongoDB databases with the API list and respect the page's collection exclusions."""
    route, container = db._db(bench, "mongodb", "mongo:7.0.28")
    bench.step = "Write orders, cache and history in each database"
    _documents(container, 1)
    control = db._schedule(bench, route, databases_to_backup="shop:cache,history|accounts")
    files = [db._backup_file(row) for row in db._successful(bench, control, count=2)]
    bench.step = "Request both full databases with the comma list in the API description"
    schedule = db._schedule(bench, route, databases_to_backup="shop,accounts")
    rows = _finished(bench, schedule, 1)
    if len(rows) == 1:
        # A first archive can be ready before the job starts the second one.
        time.sleep(8)
        rows = _finished(bench, schedule, 1)

    for path in files:
        bench.step = "Recover one archive at a time to check the scope of each exclusion"
        shop = PurePosixPath(path).name.startswith("mongo-dump-shop-")
        _documents(container, 2)
        status = _restore(bench, route, path)
        revisions = _documents(container)
        source = "shop" if shop else "accounts"
        check(status == "finished" and revisions == ("122222" if shop else "222111"),
              f"Page format, {source} archive, import {status}, {_recovered(revisions)}")

    bench.step = "Recover all the files of the comma list and check the same six documents"
    _documents(container, 2)
    statuses = [_restore(bench, route, db._backup_file(r)) if r["status"] == "success" else r["status"]
                for r in rows]
    revisions = _documents(container)
    check(all(s == "finished" for s in statuses) and revisions == "111111",
          f"Page exclusions correct, API comma list produced {len(rows)} record(s), "
          f"backup or import {','.join(statuses)}, {_recovered(revisions)}")


def _pg_files(rows):
    files = {}
    for row in rows:
        path = db._backup_file(row)
        for target in ("sales", "logs"):
            if PurePosixPath(path).name.startswith(f"pg-dump-{target}-"):
                files[target] = (row["uuid"], path, row["size"])
    check(len(files) == len(rows), "Could not distinguish the successful sales and logs files")
    return files


def test_PRSJ_62(bench):
    """Keep two successful backups per database when removing an oversized third backup."""
    route, container = db._db(bench, postgres_db="postgres")
    bench.step = "Create a small sales database and a larger logs database"
    for target in ("sales", "logs"):
        db._query(container, PG, f"CREATE DATABASE {target}")
        db._write_row(container, PG, target)
    db._query(container, PG, "CREATE TABLE payload AS SELECT gen_random_uuid() AS data "
              "FROM generate_series(1, 25000)", "logs")
    schedule = db._schedule(bench, route, databases_to_backup="sales,logs",
                            database_backup_retention_amount_locally=2,
                            database_backup_retention_days_locally=0,
                            database_backup_retention_max_storage_locally=0)
    first = db._successful(bench, schedule, count=2)
    old = _pg_files(first)
    previous = {r["uuid"] for r in first}

    bench.step = "Make only sales unavailable for one run and shrink logs"
    db._query(container, PG, "ALTER DATABASE sales RENAME TO sales_offline")
    db._query(container, PG, "DROP TABLE payload", "logs")
    time.sleep(5)  # The worker releases the schedule lock after it publishes the result.
    bench.api("PATCH", schedule, 200, {"backup_now": True})
    middle = _finished(bench, schedule, 2, previous)
    statuses = sorted(r["status"] for r in middle)
    check(statuses == ["failed", "success"], f"With only sales unavailable the results were {','.join(statuses)}")
    good = _pg_files([r for r in middle if r["status"] == "success"])
    check("logs" in good, "Only sales reported success while sales was unavailable")
    logs = good["logs"]
    previous.update(r["uuid"] for r in middle)
    bench.step = "Check that the failure and the logs backup kept the earlier sales file"
    check(db._file_exists(old["sales"][1]), "The sales file disappeared after one failed sales backup")

    bench.step = "Restore the sales name and set a size limit that fits all four small backups"
    db._query(container, PG, "ALTER DATABASE sales_offline RENAME TO sales")
    for target in ("sales", "logs"):
        db._change_row(container, PG, target)
    limit = 0.0001
    time.sleep(5)
    bench.api("PATCH", schedule, 200, {"backup_now": True, "database_backup_retention_max_storage_locally": limit})
    latest = _pg_files(db._successful(bench, schedule, count=2, previous=previous))
    expected = [old["sales"], logs, latest["sales"], latest["logs"]]
    small = sum(size for _, _, size in expected)
    check(small < limit * 1024 ** 3 < old["logs"][2], "The archives did not span the size limit")
    bench.step = "Count surviving records and files after the third logs backup is removed"
    wait(lambda: not db._file_exists(old["logs"][1]) and
         all(r["uuid"] != old["logs"][0] for r in db._executions(bench, schedule)),
         "the oversized logs archive and its record to be removed", 30)
    kept = {r["uuid"] for r in db._executions(bench, schedule) if r["status"] == "success"}
    records = [uuid in kept for uuid, _, _ in expected]
    files = [db._file_exists(path) for _, path, _ in expected]
    check(all(records + files),
          f"Four small backups total {small} bytes under {int(limit * 1024 ** 3)}, large logs removed, "
          f"sales records/files {sum(records[::2])}/{sum(files[::2])}, "
          f"logs records/files {sum(records[1::2])}/{sum(files[1::2])}, first sales file kept {int(files[0])}")


def _clickhouse(container, sql):
    return db._exec(container, "sh", "-ec",
                    'clickhouse-client --host "$(hostname -i | cut -d" " -f1)" --connect_timeout 2 '
                    '--user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" '
                    '--database "$CLICKHOUSE_DB" --query "$1"', "query", sql)


def _sales_ready(container):
    try:
        return _clickhouse(container, "SELECT currentDatabase()") == "sales"
    except CheckFailed:
        return False


def _clickhouse_tables(bench, schedule):
    [row] = _finished(bench, schedule, 1)
    if row["status"] != "success":
        return f"{row['status']} for {_recorded_name(row)}"
    path = db._backup_file(row)
    with zipfile.ZipFile(io.BytesIO(db._host_output("cat", "--", path))) as archive:
        names = [entry.lstrip("/") for entry in archive.namelist()]
    # The native ZIP includes the DDL of every saved table, even on an empty server.
    saved = [target for target, table in (("sales", "orders"), ("default", "receipts"))
             if any(entry.endswith(f"metadata/{target}/{table}.sql") for entry in names)]
    return " and ".join(saved) or f"neither table in ZIP for {_recorded_name(row)}"


def _clickhouse_volume(container):
    return next((m.get("Name") for m in inspect(container)["Mounts"]
                 if m["Destination"] == "/var/lib/clickhouse"), None)


def test_PRSJ_63(bench):
    """Back up the active ClickHouse table after a restart when CLICKHOUSE_DB selects the database."""
    route, container = engines._create(bench, "clickhouse", clickhouse_admin_user="shopuser")
    bench.step = "Select sales before first start"
    bench.api("POST", route + "/envs", 201, {"key": "CLICKHOUSE_DB", "value": "sales"})
    started = engines._start(bench, route, container)
    wait(lambda: _sales_ready(container), "a ClickHouse query in sales", 65)
    volume = _clickhouse_volume(container)
    bench.step = "Write distinct tables to the configured and built-in databases"
    for table in ("sales.orders", "default.receipts"):
        _clickhouse(container, f"CREATE TABLE {table} (id UInt32) ENGINE = MergeTree ORDER BY id")
        _clickhouse(container, f"INSERT INTO {table} VALUES (42)")
    time.sleep(10)
    engines._start(bench, route, container, started)
    bench.step = "Read the two tables after a clean stop and start"
    wait(lambda: _sales_ready(container), "ClickHouse sales after restart", 60)
    same = bool(volume and volume == _clickhouse_volume(container))
    for table in ("sales.orders", "default.receipts"):
        try:
            found = _clickhouse(container, f"SELECT id FROM {table}") == "42"
        except CheckFailed:
            raise CheckFailed(f"After restart {table} was unreadable, same data volume {same}") from None
        check(found, f"After restart {table} lacked the saved row, same data volume {same}")
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running ClickHouse status", 60)
    named = _clickhouse_tables(bench, db._schedule(bench, route, databases_to_backup="sales"))
    default = _clickhouse_tables(bench, _default_backup(bench, route))
    check(same and named == default == "sales",
          f"Both rows survived restart, same volume {same}, named ClickHouse backup {named}, default backup {default}")
