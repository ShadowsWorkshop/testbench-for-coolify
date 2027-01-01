"""Volume and S3 recovery checks for disposable runners.

Predictions from PHP v4.8.0-rc.2 and Go origin/laravel-go, before a run.
PHP job paths are in app/Jobs and Go job paths in backend/internal/jobs/backups.

PRSJ-64 and PRSJ-65. Stop two users of one volume for an archive. The
worker uses the main container's network. Both should come back and the
saved file should be readable. The jobs replay the stop order on start.
The worker can fail to start while the main container is still stopped.
With one S3 destination a complete object can hide this error and clear
the recovery flag. Locally the error can discard the finished archive.
PHP VolumeBackupJob.php:145-155,167-184,263-280,426-456,630-648,
VolumeBackupRecoveryJob.php:278-295. Go volume.go:236-256,287-292,
309-328,466-479, volume_recovery.go:214-221 and
backend/internal/backupstorage/stream.go:52-63.

PRSJ-66. Fail the archive after both containers stop. The worker needs
its main service to be healthy. The recovery commands can start the
worker too early, see a successful Docker start and leave it stopped.
PHP VolumeBackupJob.php:451-456, VolumeBackupRecoveryJob.php:278-295.
Go volume.go:322-328, volume_recovery.go:214-221.

PRSJ-67. Switch from separate database dumps to one dump of all databases
and move future uploads to a new storage. If the first upload fails, keep
the local dump and both last good S3 copies. The jobs can count both old
databases as inactive and delete one even without any new S3 copy.
PHP DatabaseBackupJob.php:520-528,570-571, app/Models/ScheduledDatabaseBackup.php:129-130,
bootstrap/helpers/databases.php:516-518,611-648. Go database.go:596-600,730-744,
retention.go:74-77,164-165,249-252,281-299.

PRSJ-68. Lose the empty destination bucket during a stopped backup.
"Delete after S3 upload" suggests a local copy stays if upload fails.
With one MinIO destination the jobs can stream the only copy and leave
no archive of the change. Check the previous backup and the retry too.
PHP VolumeBackupJob.php:114-136,266-295 and resources/views/livewire/project/
shared/storages/volume-backups/s3.blade.php:35-39. Go volume.go:198-203,
218-230,472-498 and resources/js/inertia/components/volume-backups/ScheduleSettings.svelte:186.

PRSJ-69. Recover a sparse application file into the original and a second
volume. Even if the data and permissions match, a large sparse file can
need much more free space to restore than it occupied. Both tar commands
omit sparse file support. PHP VolumeBackupJob.php:391-395, Go volume.go:215-216.
"""
import gzip
import json
from pathlib import PurePosixPath
import subprocess
import time

from ..bench import CheckFailed, check, docker, name, wait
from ..running import inspect, service
from . import test_running_backups as files
from . import test_storage_backups as s3
from . import test_volume_restore as volumes


def _state(container):
    row = inspect(container["Id"])
    if not row:
        return "missing"
    state = row["State"]
    if state["Restarting"]:
        return "restarting"
    if not state["Running"]:
        return f"stopped (exit {int(state['ExitCode'])})"
    return "restarted" if state["StartedAt"] != container["State"]["StartedAt"] else "never stopped"


def _backup(bench, path):
    uuid = volumes._start(bench, path)
    bench.step = "Wait for the requested archive and recovery work"
    return volumes._execution(bench, path, uuid)


def _worker_check(worker):
    def reads():
        return volumes._exec_text(worker["Id"], "cat", "/input/order") == "original"

    before = reads()
    if before or not _state(worker).startswith("stopped"):
        return before, "not needed" if before else "not tried"
    # Keep the observed failure. Check if a later start alone repairs it.
    try:
        docker("start", worker["Id"])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False, "failed"
    return False, "reads file" if reads() else "unreadable"


def _network_pair(bench, remote):
    storage, bucket = s3._valid_storage(bench) if remote else (None, None)
    route, (main, worker) = service(bench, f"""services:
  main:
    image: {volumes.IDLE}
    init: true
    command: ["sleep", "86400"]
    volumes:
      - shared:/documents
  worker:
    image: {volumes.IDLE}
    init: true
    command: ["sleep", "86400"]
    network_mode: service:main
    volumes:
      - shared:/input
volumes:
  shared:
""", "main", "worker")
    bench.step = "Check that the worker uses the main network and reads the same document"
    check(worker["HostConfig"]["NetworkMode"].startswith("container:"),
          "The service did not give the worker the main container's network")
    docker("exec", main["Id"], "sh", "-ec", "printf original > /documents/order")
    check(volumes._exec_text(worker["Id"], "cat", "/input/order") == "original",
          "The running worker did not see the original document")
    order = docker("ps", "-q", "--no-trunc").splitlines()
    worker_first = order.index(worker["Id"]) < order.index(main["Id"])
    if remote:
        path = s3._volume(bench, route, "/documents")
        s3._volume_schedule(bench, path, storage, stop_during_backup=True, disable_local_backup=True)
    else:
        path = volumes._schedule(bench, route, "/documents", stop=True)
    row = _backup(bench, path)
    bench.step = "Read the archived document and check both users after the backup"
    if remote:
        objects = s3._keys(bucket)
        saved = len(objects) == 1 and s3._members(s3._object(bucket, objects[0])).get("order") == b"original"
    else:
        saved = False
        if row.get("filename") and files._file_exists(volumes._archive_path(row["filename"])):
            archive = files._host_output("cat", "--", row["filename"])
            saved = s3._members(archive).get("order") == b"original"
    time.sleep(5)
    primary, sidecar = _state(main), _state(worker)
    readable, retry = _worker_check(worker)
    check(row["status"] == "success" and saved and primary == sidecar == "restarted" and readable,
          f"Backup {row['status']}, archived document {int(saved)}, worker first {int(worker_first)}, "
          f"main {primary}, worker {sidecar}, worker reads document {int(readable)}, later start {retry}")


def test_PRSJ_64(bench):
    """Restart both users of a shared network after a stopped volume backup to S3."""
    _network_pair(bench, remote=True)


def test_PRSJ_65(bench):
    """Keep the local archive and restart both users when one needs the other's network."""
    _network_pair(bench, remote=False)


def test_PRSJ_66(bench):
    """Wait for a healthy service before restarting its worker after an archive failure."""
    # The worker requires the same readiness signal as the Compose health check.
    # A slow shutdown leaves time to cause the same helper conflict as PRVL-04.
    main_code = """import signal, time
from pathlib import Path
ready = Path('/documents/ready')
def stop(*args):
    ready.unlink(missing_ok=True)
    time.sleep(5)
    raise SystemExit
signal.signal(signal.SIGTERM, stop)
time.sleep(8)
ready.touch()
signal.pause()
"""
    route, (main, worker) = service(bench, f"""services:
  main:
    image: {volumes.IDLE}
    init: true
    command: {json.dumps(["python", "-c", main_code])}
    stop_grace_period: 15s
    healthcheck:
      test: ["CMD-SHELL", "test -f /documents/ready"]
      interval: 1s
      timeout: 2s
      retries: 30
    volumes:
      - shared:/documents
  worker:
    image: {volumes.IDLE}
    init: true
    restart: "no"
    depends_on:
      main:
        condition: service_healthy
    command: ["sh", "-ec", "test -f /input/ready || exit 42; exec sleep 86400"]
    volumes:
      - shared:/input
volumes:
  shared:
""", "main", "worker")
    bench.step = "Confirm that Compose started the worker after the health check"
    check(worker["HostConfig"]["RestartPolicy"]["Name"] == "no", "The worker has an automatic restart policy")
    docker("exec", worker["Id"], "sh", "-ec", "test -f /input/ready && printf original > /input/order")
    path = volumes._schedule(bench, route, "/documents", stop=True)
    uuid = volumes._start(bench, path)
    blocker = docker("create", "--name", "volume-backup-" + uuid, volumes.IDLE)
    try:
        bench.step = "Wait for the archive helper to fail after shutdown"
        row = volumes._execution(bench, path, uuid)
    finally:
        if inspect(blocker):
            docker("rm", blocker)
    check(row["status"] == "failed", "The archive did not encounter the helper conflict")
    bench.step = "Allow the service to become healthy again and check its worker"
    time.sleep(13)
    primary, child = _state(main), _state(worker)
    ready = volumes._exec_text(main["Id"], "sh", "-ec", "test -f /documents/ready") == ""
    saved = volumes._exec_text(main["Id"], "cat", "/documents/order") == "original"
    reads, retry = _worker_check(worker)
    check(primary == child == "restarted" and ready and saved and reads,
          f"Archive failed, main {primary}, ready {int(ready)}, original file {int(saved)}, "
          f"worker {child} (42 means started before ready), worker reads file {int(reads)}, later start {retry}")


def _remove_empty_bucket(bucket):
    check(not s3._keys(bucket), "The temporary bucket was not empty")
    check(s3._s3("DELETE", "/" + bucket).status_code == 204, "The empty test bucket could not be removed")


def test_PRSJ_67(bench):
    """Keep the last S3 copy of each database if the first combined upload to a new storage fails."""
    first, original = s3._valid_storage(bench)
    second, empty = s3._valid_storage(bench)
    route, container = files._db(bench, postgres_db="sales")
    pg = "postgresql"
    bench.step = "Write a different order to each database and keep one S3 copy per database"
    files._query(container, pg, "CREATE DATABASE accounts")
    for target in ("sales", "accounts"):
        files._write_row(container, pg, target, marker=target + "_original")
    schedule = files._schedule(bench, route, databases_to_backup="sales,accounts", save_s3=True,
                               s3_storage_uuid=first, disable_local_backup=True,
                               database_backup_retention_amount_s3=1)
    old = files._successful(bench, schedule, count=2)
    paths = {}
    for row in old:
        path = files._path(row, "databases")
        for target in ("sales", "accounts"):
            if PurePosixPath(path).name.startswith(f"pg-dump-{target}-"):
                paths[target] = path
        data = s3._object(original, path)
        check(data.startswith(b"PGDMP") and len(data) == row["size"] and not files._file_exists(path),
              "The first run did not make two complete S3-only backups")
    check(len(paths) == 2, "The first run did not save both databases under their names")
    bench.step = "Check that the first sales file can restore the old order directly from S3"
    files._change_row(container, pg)
    files._restore(bench, route, paths["sales"].lstrip("/"), source="s3", s3_storage_uuid=first, replace_existing=True)
    check(files._query(container, pg, files.READ) == "sales_original", "The first S3 restore failed")
    bench.step = "Change both rows and switch to one dump of all databases on a new storage"
    for target in ("sales", "accounts"):
        files._query(container, pg, f"UPDATE probe_data SET marker = '{target}_new'", target)
    bench.api("PATCH", schedule, 200, {"dump_all": True, "s3_storage_uuid": second})
    changed = s3._saved(bench, route, schedule)
    check(changed["dump_all"] and changed["disable_local_backup"] and changed["save_s3"]
          and changed["s3_storage_uuid"] == second, "The combined backup did not select the new storage")
    _remove_empty_bucket(empty)
    time.sleep(5)
    bench.step = "Run the combined backup with only the new destination unavailable"
    bench.api("PATCH", schedule, 200, {"backup_now": True})
    [latest] = files._successful(bench, schedule, previous={r["uuid"] for r in old})
    bench.step = "Verify the local fallback contains both new rows"
    local = files._backup_file(latest)
    dump = gzip.decompress(files._host_output("cat", "--", local))
    check(b"sales_new" in dump and b"accounts_new" in dump, "The combined local dump lacks a new row")
    check(s3._s3("GET", "/" + empty, "list-type=2").status_code == 404,
          "The new storage became available during the failure check")
    # The worker applies retention after recording the successful local dump.
    time.sleep(8)
    bench.step = "Check both old objects, their history and the same sales import after retention"
    keys = s3._keys(original)
    sales = paths["sales"].lstrip("/") in keys
    accounts = paths["accounts"].lstrip("/") in keys
    history = {r["uuid"] for r in files._executions(bench, schedule)}
    left = sum(r["uuid"] in history for r in old)
    response = bench.http.post(route + "/imports", json=dict(
        source="s3", path=paths["sales"].lstrip("/"), s3_storage_uuid=first, replace_existing=True))
    if response.status_code == 202:
        activity = response.json()["id"]
        wait(lambda: bench.api("GET", f"{route}/imports/{activity}")["status"] in ("finished", "failed", "error"),
             "the second import of the previous sales file", 60)
    recovered = files._query(container, pg, files.READ) == "sales_original"
    check(sales and accounts and left == 2 and recovered,
          f"Combined dump local only, original S3 copies sales {int(sales)}, accounts {int(accounts)}, "
          f"old records {left}/2, repeat sales import HTTP {response.status_code}, old row recovered {int(recovered)}")


def test_PRSJ_68(bench):
    """Recover the latest edit if the upload fails with Delete after S3 upload selected."""
    storage, bucket = s3._valid_storage(bench)
    volume = name()
    docker("volume", "create", volume)
    route, writer, helper = volumes._shared_service(bench, volume, slow=True)
    bench.step = "Keep a good local archive before enabling the new storage"
    docker("exec", writer["Id"], "sh", "-ec", "printf original > /probe/order")
    path = volumes._schedule(bench, route, "/probe")
    old = _backup(bench, path)
    old_file = files._backup_file(old, "volumes")
    bench.step = "Change the order and select Delete after S3 upload"
    docker("exec", writer["Id"], "sh", "-ec", "printf changed > /probe/order")
    bench.api("PUT", path, 200, dict(frequency=s3.FREQUENCY, enabled=False, save_s3=True,
                                     s3_storage_uuid=storage, disable_local_backup=True, stop_during_backup=True))
    time.sleep(3)
    uuid = volumes._start(bench, path)
    bench.step = "Wait until the storage check passed and the writer is shutting down"
    wait(lambda: volumes._exec_text(writer["Id"], "sh", "-ec", "test -f /probe/.stopping") == "",
         "the writer to enter its ten second shutdown", 50)
    _remove_empty_bucket(bucket)
    initial = volumes._execution(bench, path, uuid, terminal=False, with_filename=True)
    requested = volumes._archive_path(initial["filename"])
    bench.step = "Wait for the upload failure and check the available copies"
    row = volumes._execution(bench, path, uuid)
    previous = files._file_exists(old_file) and s3._members(files._host_output("cat", "--", old_file)).get(
        "order") == b"original"
    local = files._file_exists(requested) and s3._members(files._host_output("cat", "--", requested)).get(
        "order") == b"changed"
    writer_state, helper_state = _state(writer), _state(helper)
    if s3._s3("GET", "/" + bucket, "list-type=2").status_code == 404:
        check(s3._s3("PUT", "/" + bucket).status_code == 200, "The test bucket could not be recreated")
    remote = (requested.lstrip("/") in s3._keys(bucket)
              and s3._members(s3._object(bucket, requested)).get("order") == b"changed")
    bench.step = "Validate the repaired destination and retry the same stopped backup"
    result = bench.api("POST", f"s3-storages/{storage}/validate", 200, {})
    check(result.get("valid") is True, "The repaired destination did not validate")
    time.sleep(4)
    retry = _backup(bench, path)
    uploaded = (retry["status"] == "success" and retry.get("filename")
                and retry["filename"].lstrip("/") in s3._keys(bucket)
                and s3._members(s3._object(bucket, retry["filename"])).get("order") == b"changed")
    check(previous and (remote or local) and writer_state == helper_state == "restarted" and uploaded,
          f"First upload job {row['status']}, previous file {int(previous)}, changed file local {int(local)}, "
          f"S3 {int(remote)}, writer {writer_state}, helper {helper_state}, retry saved change {int(bool(uploaded))}")


def _extract(archive, directory):
    # Only the two fresh Docker mounts of this application. Use the same GNU tar
    # reader with numeric IDs for the control and for both Coolify restores.
    result = subprocess.run(["sudo", "-n", "tar", "--sparse", "--numeric-owner", "-xzpf", "-", "-C", directory],
                            input=archive, capture_output=True, timeout=30)
    check(result.returncode == 0, "The runner could not restore the application archive")


def _allocated(directory):
    return int(files._host_output("stat", "-c", "%b", "--", directory + "/March index")) * 512


def test_PRSJ_69(bench):
    """Recover a sparse application file on both volumes without filling its unused space."""
    route, app = volumes._app(bench)
    mounts = {m["Destination"]: m["Source"] for m in app["Mounts"] if m["Type"] == "volume"}
    source, target = mounts["/probe"], mounts["/other"]
    check(source and target and source != target, "The two test volumes must be distinct")
    bench.step = "Create a small sparse index, hidden file, symbolic link and empty folder"
    docker("exec", app["Id"], "sh", "-ec", """
        cd /probe
        printf first > 'March index'
        printf Z | dd of='March index' bs=1 seek=16777215 conv=notrunc 2>/dev/null
        chown 1234:2345 'March index'
        chmod 640 'March index'
        mkdir empty
        printf hidden > .state
        ln -s 'March index' current
    """)
    original = _allocated(source)
    check(0 < original < 1024 ** 2, "The source filesystem did not create a sparse file")
    bench.step = "Verify a sparse control archive on the second volume"
    control = files._host_output("tar", "--sparse", "--numeric-owner", "-czf", "-", "-C", source, ".")
    _extract(control, target)
    baseline = _allocated(target)
    check(0 < baseline < 1024 ** 2, "The control restore failed to keep the empty space in the index")
    path = volumes._schedule(bench, route, "/probe")
    row = _backup(bench, path)
    archive = files._host_output("cat", "--", files._backup_file(row, "volumes"))
    bench.step = "Restore into the original and the empty second volume and check through the running application"
    for mount in ("/probe", "/other"):
        docker("exec", app["Id"], "sh", "-ec", 'cd "$1"; rm current "March index" .state; rmdir empty', "sh", mount)
        _extract(archive, mounts[mount])
        correct = volumes._exec_text(app["Id"], "sh", "-ec", """
            cd "$1"
            test -d empty
            test -z "$(ls -A empty)"
            test "$(cat .state)" = hidden
            test "$(readlink current)" = 'March index'
            test "$(stat -c '%u:%g:%a:%s' 'March index')" = 1234:2345:640:16777216
            test "$(head -c 5 current)" = first
            test "$(tail -c 1 current)" = Z
            echo recovered
        """, "sh", mount)
        check(correct == "recovered", f"Restored content, link, owner, mode or folders differed on {mount}")
        # The other mount still holds the control copy during the first comparison.
        check(s3._host("cmp", "-s", "--", source + "/March index", target + "/March index").returncode == 0,
              f"The restored index differs from the original on {mount}")
    own, other = _allocated(source), _allocated(target)
    check(max(own, other) < 1024 ** 2,
          f"Contents and permissions recovered, allocated bytes before {original}, control {baseline}, "
          f"original volume {own}, second volume {other}")
