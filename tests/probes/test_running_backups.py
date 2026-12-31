"""Check that local Coolify backups contain the data users need to recover."""
import datetime
import io
import json
import os
from pathlib import PurePosixPath
import re
import subprocess
import tarfile
import time

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import containers, queue
from ..running import database, host, inspect, running, service
from ..workloads import healthy

POSTGRES = "postgres:15.15-alpine"
FREQUENCY = "0 0 * * *"
BEFORE = "Été à Lyon - Original"
AFTER = "Hiver à Paris - Changed"
READ = "SELECT marker FROM probe_data"


def _exec(container, *args):
    try:
        return docker("exec", container, *args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The database or volume command failed") from None


def _query(container, engine, sql, target=""):
    if engine == "postgresql":
        script = ('PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -XAtq -v ON_ERROR_STOP=1 '
                  '-U "$POSTGRES_USER" -d "${2:-$POSTGRES_DB}" -c "$1"')
    elif engine == "mysql":
        script = ('MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql -h 127.0.0.1 -u root '
                  '--default-character-set=utf8mb4 -NBr "${2:-$MYSQL_DATABASE}" -e "$1"')
    else:
        script = ('MYSQL_PWD="$MARIADB_ROOT_PASSWORD" mariadb -h 127.0.0.1 -u root '
                  '--default-character-set=utf8mb4 -NBr "${2:-$MARIADB_DATABASE}" -e "$1"')
    return _exec(container, "sh", "-ec", script, "query", sql, target)


def _sql_ready(container, engine):
    def answers():
        try:
            return _query(container, engine, "SELECT 1") == "1"
        except CheckFailed:
            return False

    wait(answers, "a SQL reply over TCP", 60)


def _db(bench, engine="postgresql", image=POSTGRES, **fields):
    route, _ = database(bench, engine, image, **fields)
    container = route.split("/")[1]
    bench.step = f"Wait for the running {engine} database"
    healthy(container)
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running database status", 90)
    if engine != "mongodb":
        _sql_ready(container, engine)
    return route, container


def _write_row(container, engine, target="", marker=BEFORE):
    _query(container, engine, "CREATE TABLE probe_data (marker VARCHAR(100) NOT NULL)", target)
    _query(container, engine, f"INSERT INTO probe_data VALUES ('{marker}')", target)
    check(_query(container, engine, READ, target) == marker, "The original row is missing")


def _change_row(container, engine, target=""):
    _query(container, engine, f"UPDATE probe_data SET marker = '{AFTER}'", target)
    check(_query(container, engine, READ, target) == AFTER, "The post-backup change did not persist")


def _schedule(bench, route, **fields):
    bench.step = "Create a schedule and run a local backup"
    data = dict(frequency=FREQUENCY, enabled=False, backup_now=True, save_s3=False) | fields
    created = bench.api("POST", route + "/backups", 201, data)
    return f"{route}/backups/{created['uuid']}"


def _executions(bench, schedule):
    # The 4.8 release returns a list. The API description on main wraps it in "executions".
    rows = bench.api("GET", schedule + "/executions")
    return (rows["executions"] if isinstance(rows, dict) else rows) or []


def _successful(bench, schedule, count=1, previous=()):
    bench.step = "Wait for the local backup executions"

    def finished():
        rows = [row for row in _executions(bench, schedule) if row["uuid"] not in previous]
        check(len(rows) <= count, "The backup produced too many executions")
        for row in rows:
            check(row["status"] in ("queued", "pending", "running", "in_progress", "success"),
                  "A local backup execution did not succeed")
        if len(rows) == count and all(row["status"] == "success" for row in rows):
            return rows
        return None

    return wait(finished, "successful local backup executions", 90)


def _host_output(*args, allow_missing=False):
    try:
        result = subprocess.run(["sudo", "-n", *args], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise CheckFailed("The runner could not read or prepare a local backup fixture") from None
    if allow_missing and result.returncode == 1 and not result.stderr:
        return None
    check(result.returncode == 0, "A runner command for the local backup fixture failed")
    return result.stdout


def _path(row, kind):
    value = row.get("filename")
    check(isinstance(value, str) and value.startswith(f"/data/coolify/backups/{kind}/"),
          "The backup has no filename under the local backup directory")
    path = PurePosixPath(value)
    check(".." not in path.parts and str(path) == value, "The backup filename is not a canonical server path")
    return value


def _file_exists(path):
    return _host_output("test", "-f", path, allow_missing=True) is not None


def _size(path):
    check(_file_exists(path), "The backup file is missing at the reported filename")
    return int(_host_output("stat", "-c", "%s", "--", path))


def _backup_file(row, kind="databases"):
    path = _path(row, kind)
    size = _size(path)
    check(size > 0 and row.get("size") == size, "The reported backup size differs from the file size")
    return path


def _restore(bench, route, path, **fields):
    bench.step = "Import the local backup from the server"
    data = dict(source="server", path=path) | fields
    activity = bench.api("POST", route + "/imports", 202, data)
    bench.step = "Wait for the import to finish"

    def finished():
        row = bench.api("GET", f"{route}/imports/{activity['id']}")
        check(row["id"] == activity["id"], "The import status refers to another activity")
        if row["status"] in ("queued", "pending", "running", "in_progress"):
            return False
        check(row["status"] == "finished" and row["exit_code"] == 0, "The database import failed")
        return True

    wait(finished, "a successful import", 90)


def _sql_round_trip(bench, engine, image, **fields):
    route, container = _db(bench, engine, image, **fields)
    bench.step = "Write a mixed-case row with spaces, a dash and accents"
    _write_row(container, engine)
    schedule = _schedule(bench, route)
    [row] = _successful(bench, schedule)
    bench.step = "Verify the dump file and change the row"
    path = _backup_file(row)
    _change_row(container, engine)
    _restore(bench, route, path, replace_existing=True)
    bench.step = "Read the original row after import"
    check(_query(container, engine, READ) == BEFORE, "The import did not recover the original row")


def test_PRBK_01(bench):
    """Recover a PostgreSQL row in a database with a custom name and user."""
    _sql_round_trip(bench, "postgresql", POSTGRES, postgres_db="Sales_North", postgres_user="Backup_Owner")


def test_PRBK_02(bench):
    """Recover separate PostgreSQL databases selected in the same backup schedule."""
    route, container = _db(bench)
    engine = "postgresql"
    first, second = "Sales-East", "Rapports Été"
    bench.step = "Create two databases and write different rows"
    for target, marker in ((first, BEFORE), (second, "Archive Été - Second")):
        _query(container, engine, f'CREATE DATABASE "{target}"')
        _write_row(container, engine, target, marker)
    schedule = _schedule(bench, route, databases_to_backup=f"{first}, {second}")
    rows = _successful(bench, schedule, count=2)
    bench.step = "Check that each selected database produced a separate file"
    paths = [_backup_file(row) for row in rows]
    check(len(set(paths)) == 2, "Two databases share one backup file")
    if bench.php:
        return  # PHP 4.8.0-rc.2 has no postgres_database option in its import API yet.
    bench.step = "Delete both original rows before restoring"
    for target in (first, second):
        _query(container, engine, "DELETE FROM probe_data", target)
        check(_query(container, engine, READ, target) == "", "The source still contains the saved row")
    # The API does not expose database_name. Identify each snapshot by its restored row.
    recovered = set()
    for path, target in zip(paths, ("Recovery-East", "Recovery_West"), strict=True):
        _restore(bench, route, path, postgres_database=target, create_database=True)
        bench.step = "Read the recovered row in its selected destination"
        recovered.add(_query(container, engine, READ, target))
    check(recovered == {BEFORE, "Archive Été - Second"}, "The two archives did not recover both original rows")


def test_PRBK_03(bench):
    """Recover two PostgreSQL databases from one dump-all archive."""
    route, container = _db(bench, postgres_db="Inventory_North", postgres_user="Inventory_Owner")
    engine = "postgresql"
    extra = "History-West"
    bench.step = "Write distinct rows to the default database and a second database"
    _query(container, engine, f'CREATE DATABASE "{extra}"')
    _write_row(container, engine)
    _write_row(container, engine, extra, "Été - History")
    schedule = _schedule(bench, route, dump_all=True, databases_to_backup="Inventory_North")
    [row] = _successful(bench, schedule)
    bench.step = "Verify the cluster dump and change both rows"
    path = _backup_file(row)
    _change_row(container, engine)
    _change_row(container, engine, extra)
    _restore(bench, route, path, dump_all=True)
    bench.step = "Read both databases after importing the cluster dump"
    check(_query(container, engine, READ) == BEFORE, "The default database did not recover its row")
    check(_query(container, engine, READ, extra) == "Été - History", "The second database did not recover its row")


def test_PRBK_04(bench):
    """Recover a MySQL row in a custom database."""
    _sql_round_trip(bench, "mysql", "mysql:8.4.7", mysql_database="Sales_North", mysql_user="Sales_Owner")


def test_PRBK_05(bench):
    """Recover a MariaDB row in a custom database."""
    _sql_round_trip(bench, "mariadb", "mariadb:11.4.8", mariadb_database="Sales_North", mariadb_user="Sales_Owner")


def _mongo(container, database_name, javascript):
    query = f"const probe = db.getSiblingDB({json.dumps(database_name)}); {javascript}"
    return _exec(container, "sh", "-ec",
                 'mongosh --quiet --host 127.0.0.1 --authenticationDatabase admin '
                 '-u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --eval "$1"',
                 "query", query)


def test_PRBK_06(bench):
    """Recover a MongoDB document from a named database backup."""
    route, container = _db(bench, "mongodb", "mongo:7.0.28", mongo_initdb_root_username="Backup_Owner")
    target, other = "Rapports-Été", "OutsideSelection"
    read = 'print(probe.probe_data.findOne({_id: 1})?.marker ?? "missing")'
    bench.step = "Write a document in the selected MongoDB database and in a second database"
    for db_name in (target, other):
        _mongo(container, db_name, f"probe.probe_data.insertOne({{_id: 1, marker: {json.dumps(BEFORE)}}})")
        check(_mongo(container, db_name, read) == BEFORE, "An original MongoDB document is missing")
    schedule = _schedule(bench, route, databases_to_backup=target)
    [row] = _successful(bench, schedule)
    bench.step = "Verify the MongoDB archive and change both documents"
    path = _backup_file(row)
    for db_name in (target, other):
        _mongo(container, db_name, f"probe.probe_data.updateOne({{_id: 1}}, {{$set: {{marker: {json.dumps(AFTER)}}}}})")
        check(_mongo(container, db_name, read) == AFTER, "The MongoDB change did not persist")
    _restore(bench, route, path, replace_existing=True)
    bench.step = "Check that only the selected database recovered its original document"
    check(_mongo(container, target, read) == BEFORE, "The import did not recover the original MongoDB document")
    check(_mongo(container, other, read) == AFTER, "The import also replaced data in the unselected database")


def _two_files(bench):
    route, container = _db(bench)
    bench.step = "Create two databases and write data for the deletion check"
    for target in ("One-East", "Two-West"):
        _query(container, "postgresql", f'CREATE DATABASE "{target}"')
        _write_row(container, "postgresql", target)
    schedule = _schedule(bench, route, databases_to_backup="One-East,Two-West")
    rows = _successful(bench, schedule, count=2)
    bench.step = "Compare the two execution records with the server files"
    paths = [_backup_file(row) for row in rows]
    check(paths[0] != paths[1], "The execution records point to the same file")
    return schedule, rows, paths


def test_PRBK_07(bench):
    """Delete one execution and its file while keeping the other backup."""
    schedule, rows, paths = _two_files(bench)
    bench.step = "Delete one backup execution"
    bench.api("DELETE", f"{schedule}/executions/{rows[0]['uuid']}")
    bench.step = "Compare the execution list and both server files"
    check({row["uuid"] for row in _executions(bench, schedule)} == {rows[1]["uuid"]},
          "Deleting one execution changed the wrong execution records")
    check(not _file_exists(paths[0]), "The deleted execution left its backup file on the server")
    check(_size(paths[1]) == rows[1]["size"], "Deleting one execution changed the other backup file")
    bench.step = "Delete the schedule after deleting its last backup"
    bench.api("DELETE", f"{schedule}/executions/{rows[1]['uuid']}")
    check(not _executions(bench, schedule) and not _file_exists(paths[1]), "The schedule still has a backup")
    bench.api("DELETE", schedule)
    bench.api("GET", schedule + "/executions", 404)


def test_PRBK_08(bench):
    """Delete a backup schedule and all its remaining local files."""
    schedule, _, paths = _two_files(bench)
    bench.step = "Delete the schedule with both backup files still present"
    bench.api("DELETE", schedule)
    bench.step = "Check that the schedule and its local files are gone"
    bench.api("GET", schedule + "/executions", 404)
    check(not any(_file_exists(path) for path in paths), "Deleting the schedule left local backup files")


def _run_again(bench, schedule, previous, **fields):
    bench.step = "Confirm the previous result before queuing another run"
    # Coolify publishes success before the job releases its overlap lock.
    earliest = time.monotonic() + 5

    def ready():
        rows = _executions(bench, schedule)
        check(any(row["uuid"] == previous["uuid"] and row["status"] == "success" for row in rows),
              "The previous backup is missing before the next run")
        return time.monotonic() >= earliest

    wait(ready, "the previous backup to settle", 30)
    bench.step = "Update the schedule and run another local backup"
    bench.api("PATCH", schedule, 200, dict(backup_now=True) | fields)
    return _successful(bench, schedule, previous=(previous["uuid"],))[0]


def _backdate(execution, timestamp):
    # Age only the fixture record. The backup job uses created_at for days retention.
    check(re.fullmatch(r"[A-Za-z0-9_-]+", execution), "The backup execution has an invalid ID")
    sql = ("UPDATE scheduled_database_backup_executions "
           f"SET created_at = '{timestamp}' WHERE uuid = '{execution}' RETURNING uuid")
    if os.environ["DATABASE"] == "sqlite":
        script = ("import sqlite3,sys\n"
                  "with sqlite3.connect(sys.argv[1], timeout=10) as db:\n"
                  "    print(db.execute(sys.argv[2]).fetchone()[0])\n")
        updated = _host_output("python3", "-c", script, "/data/coolify/sqlite/coolify.sqlite", sql).decode().strip()
    else:
        updated = _exec("coolify-db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                        "-U", "coolify", "-d", "coolify", "-c", sql)
    check(updated == execution, "The runner did not age the selected execution")


def _pruned(bench, schedule, old, old_path, new):
    bench.step = "Wait for retention to remove the old record and its file"

    def removed():
        results = {row["uuid"] for row in _executions(bench, schedule)}
        return new["uuid"] in results and old["uuid"] not in results and not _file_exists(old_path)

    wait(removed, "retention to remove the older backup and keep the newest", 30)
    bench.step = "Check the newest file after retention"
    _backup_file(new)


def test_PRBK_09(bench):
    """Remove a local backup older than the configured retention days."""
    route, container = _db(bench)
    bench.step = "Write a row for the backup age check"
    _write_row(container, "postgresql")
    schedule = _schedule(bench, route, database_backup_retention_amount_locally=0)
    [first] = _successful(bench, schedule)
    bench.step = "Backdate the first execution and verify its age in the API"
    path = _backup_file(first)
    aged = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=3)
    _backdate(first["uuid"], aged.strftime("%Y-%m-%d %H:%M:%S"))
    [record] = _executions(bench, schedule)
    check(record["created_at"][:10] == aged.date().isoformat(), "The API did not report the aged execution")
    second = _run_again(bench, schedule, first, database_backup_retention_days_locally=1)
    _pruned(bench, schedule, first, path, second)


def test_PRBK_10(bench):
    """Remove an older local backup that is larger than the storage limit and keep the newest."""
    route, container = _db(bench)
    bench.step = "Write enough data to set a limit below the size of one backup"
    _query(container, "postgresql", "CREATE TABLE payload AS SELECT md5(i::text) AS data "
           "FROM generate_series(1, 20000) AS i")
    schedule = _schedule(bench, route, database_backup_retention_amount_locally=0)
    [first] = _successful(bench, schedule)
    bench.step = "Measure the first archive on the server"
    path = _backup_file(first)
    # Coolify keeps the newest backup outside the limit on purpose, so the limit applies to the older one.
    limit_gb = round(0.5 * first["size"] / 1024 ** 3, 7)
    second = _run_again(bench, schedule, first, database_backup_retention_max_storage_locally=limit_gb)
    check(0 < limit_gb * 1024 ** 3 < first["size"], "The configured limit is not below the older archive size")
    _pruned(bench, schedule, first, path, second)


def _volume_backup(bench, route, storage, stop=False):
    path = f"{route}/storages/{storage}/backups"
    bench.step = "Create the local backup schedule for the selected volume"
    config = bench.api("PUT", path, 201, dict(frequency=FREQUENCY, enabled=False, save_s3=False,
                                            stop_during_backup=stop))
    check(config["storage_uuid"] == storage and config["stop_during_backup"] == stop,
          "The volume schedule did not save the selected storage and stop setting")
    bench.step = "Queue the volume backup"
    run = bench.api("POST", path + "/run", 200, {})
    check(run["uuid"] == config["uuid"], "The run refers to another volume backup schedule")
    bench.step = "Read the execution record for the queued volume backup"

    def finished():
        result = bench.api("GET", path + "/executions")
        check(result["storage_uuid"] == storage and result["uuid"] == config["uuid"],
              "The execution list refers to another storage or schedule")
        for row in result["executions"] or []:
            if row["uuid"] == run["execution_uuid"]:
                if row["status"] in ("queued", "pending", "running", "in_progress"):
                    return None
                check(row["status"] == "success" and not row["local_storage_deleted"],
                      "The volume backup did not leave a successful local archive")
                return row
        return None

    row = wait(finished, "a successful local volume backup", 90)
    bench.step = "Match the volume backup record with its archive"
    return _backup_file(row, "volumes")


def _write_volume_files(bench, container, mount):
    bench.step = "Write and read two files in the selected volume"
    files = {"marker": name(), "Nested/Été 01.txt": BEFORE}
    _exec(container, "mkdir", "-p", mount + "/Nested")
    for relative, value in files.items():
        path = mount + "/" + relative
        _exec(container, "sh", "-ec", 'printf "%s" "$1" > "$2"', "write", value, path)
        check(_exec(container, "cat", path) == value, "The volume did not contain the fixture file")
    return {path: value.encode() for path, value in files.items()}


def _compare_archive(bench, archive, files, exact=False):
    bench.step = "Compare the archive paths and contents with the selected volume"
    try:
        with tarfile.open(fileobj=io.BytesIO(_host_output("cat", "--", archive)), mode="r:gz") as tar:
            members = [member for member in tar.getmembers() if member.isfile()]
            by_name = {str(PurePosixPath(member.name)): member for member in members}
            check(len(by_name) == len(members), "The volume archive contains duplicate file paths")
            check(files.keys() <= by_name.keys(), "The archive is missing files from the selected volume")
            if exact:
                check(files.keys() == by_name.keys(), "The archive contains files outside the selected fixture")
            for path, value in files.items():
                check(tar.extractfile(by_name[path]).read() == value, "The archived file differs from the volume file")
    except (tarfile.TarError, OSError, EOFError):
        raise CheckFailed("The local volume backup is not a readable tar archive") from None


def test_PRBK_11(bench):
    """Back up the selected application volume with its nested files."""
    host(bench)
    project = bench.project()
    bench.step = "Create an application with a named volume"
    app = bench.api("POST", "applications/dockerimage", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=bench.server, name=name(),
        docker_registry_image_name="nginx", docker_registry_image_tag="1.28.0-alpine",
        ports_exposes="80", autogenerate_domain=False, health_check_enabled=False))["uuid"]
    route = f"applications/{app}"
    mount = "/bench-data"
    bench.step = "Create the persistent application storage"
    storage = bench.api("POST", route + "/storages", 201,
                        dict(type="persistent", name="bench-data", mount_path=mount))["uuid"]
    deployment = queue(bench, app)
    bench.step = "Wait for the application deployment"

    def deployed():
        status = bench.api("GET", f"deployments/{deployment}")["status"]
        check(status in ("queued", "in_progress", "finished"), "The application deployment failed")
        return status == "finished"

    wait(deployed, "a finished application deployment", 150)
    [container] = wait(lambda: containers(app) or None, "the application container", 60)
    running(bench, container)
    files = _write_volume_files(bench, container, mount)
    _compare_archive(bench, _volume_backup(bench, route, storage), files, exact=True)


def test_PRBK_12(bench):
    """Back up one Compose service volume when two services use the same mount path."""
    compose = """services:
  web:
    image: nginx:1.28.0-alpine
    volumes:
      - web-data:/bench-data
  other:
    image: nginx:1.28.0-alpine
    volumes:
      - other-data:/bench-data
volumes:
  web-data:
  other-data:
"""
    route, [web, other] = service(bench, compose, "web", "other")
    mount = "/bench-data"
    files = _write_volume_files(bench, web["Id"], mount)
    _write_volume_files(bench, other["Id"], mount)
    bench.step = "Find the saved storage UUID of the web service volume"
    volumes = bench.api("GET", route + "/storages")["persistent_storages"]
    # Use the running mount to identify the right service's saved volume.
    [active] = [row for row in web["Mounts"] if row["Destination"] == mount]
    matches = [row for row in volumes if row["mount_path"] == mount and row["name"] == active["Name"]]
    check(len(matches) == 1, "The running web volume has no unique storage record")
    _compare_archive(bench, _volume_backup(bench, route, matches[0]["uuid"]), files, exact=True)


def test_PRBK_13(bench):
    """Archive PostgreSQL data files and bring the database back after the volume backup."""
    route, container = _db(bench)
    bench.step = "Find the PostgreSQL persistent data volume"
    pgdata = _exec(container, "printenv", "PGDATA")
    volumes = bench.api("GET", route + "/storages")["persistent_storages"]
    matches = [row for row in volumes if PurePosixPath(pgdata).is_relative_to(row["mount_path"])]
    check(len(matches) == 1, "PostgreSQL data is not on one saved persistent volume")
    storage = matches[0]
    mount = storage["mount_path"]
    files = _write_volume_files(bench, container, mount)
    version_path = PurePosixPath(pgdata) / "PG_VERSION"
    version = _exec(container, "cat", str(version_path))
    files[str(version_path.relative_to(mount))] = (version + "\n").encode()
    bench.step = "Write a PostgreSQL row and save the container start time"
    _write_row(container, "postgresql")
    started = healthy(container)
    archive = _volume_backup(bench, route, storage["uuid"], stop=True)
    _compare_archive(bench, archive, files)
    bench.step = "Read the row after the backup brings PostgreSQL back"
    healthy(container, previous=started)
    _sql_ready(container, "postgresql")
    check(_query(container, "postgresql", READ) == BEFORE, "The database lost its row after the volume backup")


def test_PRBK_14(bench):
    """Back up changed data after a restart and preserve both backups when stopped."""
    route, container = _db(bench)
    bench.step = "Write a PostgreSQL row and record the running container"
    started = healthy(container)
    earliest_restart = time.monotonic() + 10
    _write_row(container, "postgresql")
    schedule = _schedule(bench, route)
    [first] = _successful(bench, schedule)
    bench.step = "Verify the first file and change the live row before restart"
    first_path = _backup_file(first)
    _change_row(container, "postgresql")
    bench.step = "Wait past the start grace period before requesting restart"
    wait(lambda: time.monotonic() >= earliest_restart and
         bench.api("GET", route)["status"].startswith("running"), "a settled running database", 30)
    bench.api("POST", route + "/restart", 200, {})
    bench.step = "Wait for PostgreSQL to restart and read the changed row"
    healthy(container, previous=started)
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running status after restart", 90)
    _sql_ready(container, "postgresql")
    check(_query(container, "postgresql", READ) == AFTER, "The changed row did not survive the restart")
    second = _run_again(bench, schedule, first)
    bench.step = "Verify that the second archive did not overwrite the first"
    second_path = _backup_file(second)
    check(first_path != second_path and _size(first_path) == first["size"],
          "The second run overwrote or removed the first backup")
    bench.step = "Delete the live row before restoring the second backup"
    _query(container, "postgresql", "DELETE FROM probe_data")
    check(_query(container, "postgresql", READ) == "", "The live row was not deleted before restore")
    _restore(bench, route, second_path, replace_existing=True)
    bench.step = "Read the row recovered from the backup made after restart"
    check(_query(container, "postgresql", READ) == AFTER, "The second backup did not recover the changed row")
    bench.step = "Stop PostgreSQL before requesting another backup"
    bench.api("POST", route + "/stop", 200, {})

    def stopped():
        row = inspect(container)
        return (row is None or not row["State"]["Running"]) and not (
            bench.api("GET", route)["status"].startswith("running"))

    wait(stopped, "PostgreSQL to stop in Docker and Coolify", 90)
    bench.step = "Check that a backup request while stopped publishes no new successful backup"
    response = bench.http.patch(schedule, json={"backup_now": True})
    check(response.status_code in (200, 400, 409, 422),
          f"Unexpected HTTP {response.status_code} for a backup request while stopped")
    known = {first["uuid"], second["uuid"]}
    observe_until = time.monotonic() + (30 if response.status_code == 200 else 0)

    def no_new_success():
        check(stopped(), "The stopped backup request started the database")
        successful = {row["uuid"] for row in _executions(bench, schedule) if row["status"] == "success"}
        check(successful == known, "The stopped request changed the set of successful backups")
        return time.monotonic() >= observe_until

    wait(no_new_success, "the stopped backup observation period", 40)
    bench.step = "Confirm both earlier backup files still exist"
    _backup_file(first)
    _backup_file(second)
