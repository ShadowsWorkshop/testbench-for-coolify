import gzip
import io
import json
import subprocess
import tarfile
import time
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from ..bench import CheckFailed, check, docker, name, wait
from ..running import host, inspect, redeploy, running, service

IDLE = "python:3.12.11-alpine3.22"
REDIS = "redis:7.4.7-alpine"
SLOW_STOP = """import signal, sys, time
from pathlib import Path
def stop(*args):
    Path('/probe/.stopping').touch()
    time.sleep(10)
    sys.exit(0)
signal.signal(signal.SIGTERM, stop)
Path('/tmp/prvl-ready').write_text('ready')
signal.pause()
"""


def _schedule(bench, route, mount, *, directory=False, stop=False):
    bench.step = "Find the selected storage and save a local backup schedule"
    key = "file_storages" if directory else "persistent_storages"
    rows = bench.api("GET", route + "/storages")[key]
    matches = [row["uuid"] for row in rows if row["mount_path"] == mount]
    check(len(matches) == 1, "The selected backup storage is missing or ambiguous")
    path = f"{route}/storages/{matches[0]}/backups"
    bench.api("PUT", path, 201, {"frequency": "0 0 * * *", "enabled": False, "save_s3": False,
                                 "stop_during_backup": stop})
    return path


def _start(bench, path):
    bench.step = "Queue a manual volume backup"
    return bench.api("POST", path + "/run", 200, {})["execution_uuid"]


def _history(bench, path):
    data = bench.api("GET", path + "/executions")
    return data if isinstance(data, list) else data["executions"]


def _execution(bench, path, uuid, *, terminal=True, with_filename=False):
    def observed():
        return next((row for row in _history(bench, path) if row["uuid"] == uuid
                     and (not with_filename or row.get("filename"))
                     and (not terminal or row.get("finished_at")
                          and row["status"] in ("success", "failed"))), None)

    return wait(observed, "the requested volume backup execution", 105)


def _archive_path(value):
    check(isinstance(value, str) and bool(value), "The backup has no local archive path")
    path = PurePosixPath(value)
    check(path.is_relative_to("/data/coolify/backups/volumes") and ".." not in path.parts
          and path.name.endswith(".tar.gz"), "The backup archive path is unexpected")
    return str(path)


def _archive(row):
    check(row["status"] == "success", "The volume backup did not succeed")
    path = _archive_path(row.get("filename"))
    try:
        result = subprocess.run(["sudo", "-n", "cat", "--", path], capture_output=True, timeout=30, check=True)
    except (OSError, subprocess.SubprocessError):
        raise CheckFailed("The local volume archive could not be read") from None
    check(len(result.stdout) == int(row.get("size") or 0), "The recorded archive size is wrong")
    try:
        return tarfile.open(fileobj=io.BytesIO(gzip.decompress(result.stdout)), mode="r:")
    except (tarfile.TarError, OSError, EOFError):
        raise CheckFailed("The successful volume archive cannot be opened") from None


def _members(archive):
    try:
        return {item.name.removeprefix("./"): item for item in archive.getmembers()}
    except (tarfile.TarError, OSError, EOFError):
        raise CheckFailed("The successful volume archive is damaged") from None


def _data(archive, member):
    try:
        stream = archive.extractfile(member)
        return stream.read() if stream is not None else None
    except (tarfile.TarError, OSError, EOFError, KeyError):
        raise CheckFailed("An archived volume file cannot be read") from None


def _exec_text(container, *args):
    try:
        return docker("exec", container, *args)
    except subprocess.CalledProcessError:
        return None


def _restarted(bench, before):
    bench.step = "Verify that the same container was started after backup"

    def recovered():
        row = inspect(before["Id"])
        return row and row["State"]["Running"] and row["State"]["StartedAt"] != before["State"]["StartedAt"]

    wait(recovered, "the original volume user to restart", 75)


def _app(bench):
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Create an image application with two distinct volumes"
    app = bench.api("POST", "applications/dockerimage", 201, {
        "project_uuid": project, "environment_uuid": environment, "server_uuid": server,
        "name": name(), "autogenerate_domain": False, "docker_registry_image_name": "redis",
        "docker_registry_image_tag": "7.4.7-alpine", "ports_exposes": "6379", "health_check_enabled": False,
    })["uuid"]
    route = "applications/" + app
    for mount in ("/probe", "/other"):
        bench.api("POST", route + "/storages", 201, {"type": "persistent", "name": name(), "mount_path": mount})
    return route, redeploy(bench, route)


def test_PRVL_01(bench):
    """Keep the selected application volume's names, links and metadata in a readable archive."""
    route, row = _app(bench)
    container = row["Id"]
    filename = "-report with space\nand newline"
    bench.step = "Write metadata and distinct contents into the two mounted volumes"
    docker("exec", container, "sh", "-ec",
           'printf "payload" > "/probe/$1"; chmod 640 "/probe/$1"; chown 1234:2345 "/probe/$1"; '
           'ln "/probe/$1" /probe/hard; ln -s -- "$1" /probe/sym; mkdir /probe/empty; '
           'touch /probe/.hidden /other/foreign', "sh", filename)
    path = _schedule(bench, route, "/probe")
    saved = _execution(bench, path, _start(bench, path))

    bench.step = "Inspect the archive without extracting it onto the runner"
    with _archive(saved) as archive:
        entries = _members(archive)
        check({"empty", ".hidden", "sym", "hard", filename} <= entries.keys(), "The archive omitted volume entries")
        check("foreign" not in entries, "The archive included data from the other volume")
        check(entries["empty"].isdir(), "The empty folder is missing its directory type")
        check(entries["sym"].issym() and entries["sym"].linkname == filename, "The symbolic link was changed")
        first, second = entries[filename], entries["hard"]
        check((first.isfile() and second.islnk()) or (second.isfile() and first.islnk()),
              "The hard link was not preserved")
        check((first.uid, first.gid, first.mode & 0o777) == (1234, 2345, 0o640), "The file owner or mode changed")
        check(_data(archive, first) == b"payload", "The archived file content changed")
    current = inspect(container)
    check(current and current["State"]["Running"] and current["State"]["StartedAt"] == row["State"]["StartedAt"],
          "The live backup stopped its application")


def test_PRVL_02(bench):
    """Back up the selected added database volume instead of its default data volume."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create a stopped Redis database with a second named volume"
    uid = bench.api("POST", "databases/redis", 201, {"project_uuid": project, "server_uuid": server,
                                                     "environment_name": "production", "name": name(),
                                                     "image": REDIS, "instant_deploy": False})["uuid"]
    route = "databases/" + uid
    bench.api("POST", route + "/storages", 201, {"type": "persistent", "name": "data.v2_x",
                                                 "mount_path": "/selected"})
    bench.step = "Start the database once and mark both volumes"
    bench.api("POST", route + "/start", 200, {})
    row = running(bench, uid)
    docker("exec", row["Id"], "sh", "-ec", "touch /selected/selected-only /data/default-only")
    path = _schedule(bench, route, "/selected")
    saved = _execution(bench, path, _start(bench, path))
    bench.step = "Check which volume supplied the database archive"
    with _archive(saved) as archive:
        members = _members(archive)
        check("selected-only" in members and "default-only" not in members,
              "The database backup selected the wrong volume")


def _shared_service(bench, volume, *, slow=False):
    command = json.dumps(["python", "-c", SLOW_STOP]) if slow else json.dumps(["sleep", "86400"])
    compose = f"""services:
  helper:
    image: {IDLE}
    command: ["sleep", "86400"]
    init: true
    volumes:
      - alias:/shared
  writer:
    image: {IDLE}
    command: {command}
    init: true
    stop_grace_period: 15s
    volumes:
      - alias:/probe
volumes:
  alias:
    name: {volume}
    external: true
"""
    route, (writer, helper) = service(bench, compose, "writer", "helper")
    if slow:
        bench.step = "Wait for the fixture shutdown handler"
        wait(lambda: _exec_text(writer["Id"], "cat", "/tmp/prvl-ready") == "ready",
             "the writer shutdown handler", 45)
    return route, writer, helper


def test_PRVL_03(bench):
    """Find both users of an external volume and restart them after a stopped backup."""
    bench.step = "Create a runner-owned external Docker volume"
    volume = "prvl-external-" + name()
    docker("volume", "create", volume)
    route, writer, helper = _shared_service(bench, volume)
    bench.step = "Write through one mount and verify the other mount sees the data"
    docker("exec", helper["Id"], "sh", "-ec", "printf shared > /shared/marker")
    check(_exec_text(writer["Id"], "cat", "/probe/marker") == "shared", "The service parts do not share one volume")
    path = _schedule(bench, route, "/probe", stop=True)
    saved = _execution(bench, path, _start(bench, path))
    _restarted(bench, writer)
    _restarted(bench, helper)
    bench.step = "Read the external volume's marker in the local archive"
    with _archive(saved) as archive:
        member = _members(archive).get("marker")
        check(member is not None and _data(archive, member) == b"shared", "The external volume data is missing")


def test_PRVL_04(bench):
    """Recover both volume users and remove the partial output when archiving fails after stop."""
    bench.step = "Create a throwaway shared volume and start its users"
    volume = "prvl-failure-" + name()
    docker("volume", "create", volume)
    route, writer, helper = _shared_service(bench, volume, slow=True)
    docker("exec", helper["Id"], "sh", "-ec", "printf keep > /shared/original")
    path = _schedule(bench, route, "/probe", stop=True)
    uuid = _start(bench, path)
    bench.step = "Make this backup's temporary container name unavailable"
    # The writer's graceful shutdown leaves time to reserve the helper's name before Docker creates it.
    occupant = docker("create", "--name", "volume-backup-" + uuid, IDLE)
    try:
        initial = _execution(bench, path, uuid, terminal=False, with_filename=True)
        archive = _archive_path(initial.get("filename"))
        saved = _execution(bench, path, uuid)
        check(saved["status"] == "failed", "The forced archive failure was reported as success")
        _restarted(bench, writer)
        _restarted(bench, helper)
        bench.step = "Check original contents and cleanup of the failed archive"
        check(_exec_text(writer["Id"], "cat", "/probe/original") == "keep", "The failed backup changed existing data")
        result = subprocess.run(["sudo", "-n", "test", "!", "-e", archive], capture_output=True, timeout=30)
        check(result.returncode == 0 and saved.get("local_storage_deleted"), "The failed backup left a partial archive")
        state = Path("/tmp") / f"coolify-volume-backup-{uuid}.stopped"
        check(not state.exists(), "The failed backup left a stop-recovery file")
    finally:
        if inspect(occupant):
            docker("rm", occupant)


def test_PRVL_05(bench):
    """Reject an empty backup if its bind source disappears after validation."""
    with TemporaryDirectory(prefix="prvl-bind-") as folder:
        source = Path(folder) / "original"
        preserved = Path(folder) / "preserved"
        source.mkdir()
        (source / "kept").write_text("original data")
        command = json.dumps(["python", "-c", SLOW_STOP])
        compose = f"""services:
  writer:
    image: {IDLE}
    command: {command}
    init: true
    stop_grace_period: 15s
    volumes:
      - type: bind
        source: {source}
        target: /probe
        is_directory: true
"""
        route, (writer,) = service(bench, compose, "writer")
        bench.step = "Wait for the fixture shutdown handler"
        wait(lambda: _exec_text(writer["Id"], "cat", "/tmp/prvl-ready") == "ready",
             "the writer shutdown handler", 45)
        path = _schedule(bench, route, "/probe", directory=True, stop=True)
        uuid = _start(bench, path)
        bench.step = "Move the test directory during the controlled shutdown"
        wait(lambda: (source / ".stopping").exists(), "the writer to enter its shutdown handler", 60)
        source.rename(preserved)
        try:
            saved = _execution(bench, path, uuid)
            bench.step = "Check that the missing source did not produce a successful backup"
            check(saved["status"] == "failed", "The missing bind source was backed up as an empty directory")
            check((preserved / "kept").read_text() == "original data", "The backup changed the original directory")
        finally:
            if source.exists() and not any(source.iterdir()):
                source.rmdir()
            if not source.exists():
                preserved.rename(source)


def test_PRVL_06(bench):
    """Refuse deletion and a second backup of a schedule while its archive is in progress."""
    bench.step = "Create the shared source of a deliberately slow stop-during-backup"
    volume = "prvl-in-progress-" + name()
    docker("volume", "create", volume)
    route, _, _ = _shared_service(bench, volume, slow=True)
    path = _schedule(bench, route, "/probe", stop=True)
    uuid = _start(bench, path)
    first = _execution(bench, path, uuid, terminal=False)
    check(first["status"] == "running", "The first backup did not enter its in-progress state")
    bench.step = "Try to delete the in-progress schedule"
    bench.api("DELETE", path, 409)
    second = _start(bench, path)
    check(second != uuid, "The second request reused the active execution identifier")
    saved = _execution(bench, path, uuid)
    bench.step = "Check completion and absence of the overlapping execution"
    check(saved["status"] == "success", "The first backup failed during the overlapping request")
    end = time.monotonic() + 12

    def remained_absent():
        check(all(row["uuid"] != second for row in _history(bench, path)),
              "The overlapping backup started an execution")
        return time.monotonic() >= end

    wait(remained_absent, "the overlapping request to remain skipped", 30)
