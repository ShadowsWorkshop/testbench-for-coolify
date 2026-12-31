"""Check backups to S3 storage against a MinIO server on the runner."""
import datetime
import hashlib
import hmac
import io
import subprocess
import tarfile
from urllib.parse import quote
from xml.etree import ElementTree

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import create
from ..running import database, host, inspect, redeploy, service
from ..workloads import healthy

MINIO = "ghcr.io/coollabsio/minio:RELEASE.2025-10-15T17-29-55Z"
POSTGRES = "postgres:15.15-alpine"
IDLE = "python:3.12.11-alpine3.22"
# Coolify refuses private S3 addresses unless an admin allows them. The disposable runner therefore gets
# this non-private address on its loopback device, so the containers reach MinIO like a remote server.
ADDRESS = "11.231.0.1"
PORT = 19500
KEY = "bench-access-key"
SECRET = "bench-secret-key"
FREQUENCY = "0 0 * * *"
_started = []


def _host(*args):
    try:
        return subprocess.run(["sudo", "-n", *args], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        raise CheckFailed("A command on the runner failed") from None


def _s3(method, path, query=""):
    """Send one signed request to MinIO. The query must already be sorted and encoded."""
    now = datetime.datetime.now(datetime.timezone.utc)
    stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
    where, empty = f"127.0.0.1:{PORT}", hashlib.sha256(b"").hexdigest()
    path = quote(path, safe="/-_.~")
    signed = "host;x-amz-content-sha256;x-amz-date"
    canonical = (f"{method}\n{path}\n{query}\nhost:{where}\nx-amz-content-sha256:{empty}\n"
                 f"x-amz-date:{stamp}\n\n{signed}\n{empty}")
    scope = f"{day}/us-east-1/s3/aws4_request"
    text = f"AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = ("AWS4" + SECRET).encode()
    for part in (day, "us-east-1", "s3", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, text.encode(), hashlib.sha256).hexdigest()
    headers = {"x-amz-content-sha256": empty, "x-amz-date": stamp,
               "Authorization": f"AWS4-HMAC-SHA256 Credential={KEY}/{scope}, "
                                f"SignedHeaders={signed}, Signature={signature}"}
    url = f"http://{where}{path}" + (f"?{query}" if query else "")
    return httpx.request(method, url, headers=headers, timeout=20, trust_env=False)


def _keys(bucket):
    reply = _s3("GET", "/" + bucket, "list-type=2")
    check(reply.status_code == 200, "MinIO did not list the bucket")
    tree = ElementTree.fromstring(reply.content)
    return sorted(node.text for node in tree.iter() if node.tag.endswith("}Key"))


def _object(bucket, filename):
    reply = _s3("GET", f"/{bucket}/{filename.lstrip('/')}")
    check(reply.status_code == 200, "The backup object is missing from the bucket")
    return reply.content


def _minio(bench):
    """Start MinIO once for the file."""
    host(bench)
    if _started:
        return
    bench.step = "Start the MinIO server"
    _host("ip", "addr", "add", ADDRESS + "/32", "dev", "lo")
    try:
        subprocess.run(["docker", "pull", "-q", MINIO], check=True, capture_output=True, timeout=180)
        docker("run", "-d", "--name", name(), "-p", f"{PORT}:9000", "-e", "MINIO_ROOT_USER=" + KEY,
               "-e", "MINIO_ROOT_PASSWORD=" + SECRET, MINIO, "server", "/data")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The MinIO container could not be started") from None

    def ready():
        try:
            return _s3("GET", "/").status_code == 200
        except httpx.TransportError:
            return False

    wait(ready, "a ready MinIO server", 90)
    _started.append(True)


def _storage(bench, bucket):
    bench.step = "Add an S3 storage"
    data = dict(name=name(), endpoint=f"http://{ADDRESS}:{PORT}", bucket=bucket, region="us-east-1",
                key=KEY, secret=SECRET)
    return bench.api("POST", "s3-storages", 201, data)["uuid"]


def _valid_storage(bench):
    """Create a bucket and a validated storage for it. Return the storage UUID and the bucket."""
    _minio(bench)
    bucket = name()
    check(_s3("PUT", "/" + bucket).status_code == 200, "MinIO did not create the bucket")
    uuid = _storage(bench, bucket)
    bench.step = "Validate the S3 storage"
    result = bench.api("POST", f"s3-storages/{uuid}/validate", 200, {})
    check(result.get("valid") is True, "Coolify did not accept the working S3 storage")
    return uuid, bucket


def _database(bench):
    route, _ = database(bench, "postgresql", POSTGRES)
    container = route.split("/")[1]
    bench.step = "Wait for the running database"
    healthy(container)
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running database status", 90)
    return route, container


def _rows(bench, schedule):
    rows = bench.api("GET", schedule + "/executions")
    return (rows["executions"] if isinstance(rows, dict) else rows) or []


def _finished(bench, schedule, previous=(), timeout=120):
    """Wait for one new successful execution."""
    bench.step = "Wait for the backup execution"

    def probe():
        for row in _rows(bench, schedule):
            if row["uuid"] not in previous:
                check(row["status"] != "failed", "The backup execution failed")
                if row["status"] == "success":
                    return row
        return None

    return wait(probe, "a successful backup", timeout)


def _schedule(bench, route, **fields):
    bench.step = "Create a backup schedule"
    data = dict(frequency=FREQUENCY, enabled=False, backup_now=True) | fields
    return f"{route}/backups/{bench.api('POST', route + '/backups', 201, data)['uuid']}"


def _saved(bench, route, schedule):
    uuid = schedule.rsplit("/", 1)[1]
    rows = [row for row in bench.api("GET", route + "/backups") if row["uuid"] == uuid]
    check(len(rows) == 1, "The backup schedule is missing from the list")
    return rows[0]


def _exists(path):
    return _host("test", "-f", path).returncode == 0


def _members(data):
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
            return {member.name.removeprefix("./"): tar.extractfile(member).read()
                    for member in tar.getmembers() if member.isfile()}
    except (tarfile.TarError, OSError, EOFError):
        raise CheckFailed("The volume archive cannot be read") from None


def _volume(bench, route, mount):
    rows = bench.api("GET", route + "/storages")["persistent_storages"]
    found = [row["uuid"] for row in rows if row["mount_path"] == mount]
    check(len(found) == 1, "The persistent storage is missing from the list")
    return f"{route}/storages/{found[0]}/backups"


def _volume_schedule(bench, path, storage, **fields):
    bench.step = "Save the volume backup schedule"
    data = dict(frequency=FREQUENCY, enabled=False, save_s3=True, s3_storage_uuid=storage) | fields
    saved = bench.api("PUT", path, 201, data)
    wrong = [key for key, value in data.items() if saved.get(key) != value]
    check(not wrong, f"The saved volume schedule differs for {', '.join(wrong)}")


def _volume_run(bench, path):
    bench.step = "Run the volume backup"
    uuid = bench.api("POST", path + "/run", 200, {})["execution_uuid"]

    def probe():
        for row in _rows(bench, path):
            if row["uuid"] == uuid:
                check(row["status"] != "failed", "The volume backup failed")
                return row if row["status"] == "success" else None
        return None

    return wait(probe, "a successful volume backup", 120)


def _app_volume(bench, filename, text):
    """Deploy an application with a persistent storage that holds one file."""
    host(bench)
    _, app, _, _ = create(bench)
    route = "applications/" + app
    bench.step = "Add a persistent storage"
    bench.api("POST", route + "/storages", 201,
              dict(type="persistent", name="data.v2_x-y", mount_path="/bench-data"))
    container = redeploy(bench, route)
    bench.step = "Write data into the volume"
    docker("exec", container["Id"], "python", "-c",
           "import sys; open('/bench-data/' + sys.argv[1], 'w').write(sys.argv[2])", filename, text)
    return _volume(bench, route, "/bench-data"), container


def _restarted(bench, container):
    bench.step = "Check that the container was stopped and started again"
    before = container["State"]["StartedAt"]

    def probe():
        row = inspect(container["Id"])
        return row and row["State"]["Running"] and row["State"]["StartedAt"] != before

    wait(probe, "the container running again after the backup", 90)


def test_PRVB_01(bench):
    """Accept a working S3 storage and explain a wrong bucket name."""
    _valid_storage(bench)
    wrong = _storage(bench, "bench-missing-" + name()[-6:])
    bench.step = "Validate a storage whose bucket does not exist"
    result = bench.api("POST", f"s3-storages/{wrong}/validate", 200, {})
    check(result.get("valid") is False, "A storage with a missing bucket was accepted")
    message = str(result.get("message", "")).lower()
    check("bucket" in message, "The validation error does not mention the bucket")


def test_PRVB_02(bench):
    """Keep a database backup only on S3 when local backups are off."""
    storage, bucket = _valid_storage(bench)
    route, _ = _database(bench)
    schedule = _schedule(bench, route, save_s3=True, s3_storage_uuid=storage, disable_local_backup=True)
    row = _finished(bench, schedule)
    data = _object(bucket, row["filename"])
    check(data.startswith(b"PGDMP") and len(data) == int(row["size"]), "The S3 object is not the complete dump")
    check(not _exists(row["filename"]), "The local backup file was kept")


def test_PRVB_03(bench):
    """Turn local backups on again when the only S3 storage of a schedule is deleted."""
    storage, _ = _valid_storage(bench)
    route, _ = _database(bench)
    schedule = _schedule(bench, route, save_s3=True, s3_storage_uuid=storage, disable_local_backup=True)
    _finished(bench, schedule)
    bench.step = "Delete the S3 storage"
    bench.api("DELETE", "s3-storages/" + storage)
    saved = _saved(bench, route, schedule)
    check(not saved["save_s3"], "The schedule still uploads to S3 without a storage")
    check(not saved["disable_local_backup"], "Local backups stayed disabled without any S3 storage")


def test_PRVB_04(bench):
    """Apply local retention after the only S3 storage of a schedule is deleted."""
    storage, _ = _valid_storage(bench)
    route, _ = _database(bench)
    schedule = _schedule(bench, route, frequency="* * * * *", enabled=True, save_s3=True,
                         s3_storage_uuid=storage, disable_local_backup=True,
                         database_backup_retention_amount_locally=1)
    _finished(bench, schedule)
    bench.step = "Delete the S3 storage"
    bench.api("DELETE", "s3-storages/" + storage)
    seen = [row["uuid"] for row in _rows(bench, schedule)]
    # A manual run would save the schedule again, so wait for the scheduler.
    first = _finished(bench, schedule, seen, 150)
    check(_exists(first["filename"]), "The first local backup file is missing")
    second = _finished(bench, schedule, seen + [first["uuid"]], 150)
    check(_exists(second["filename"]), "The second local backup file is missing")
    bench.step = "Wait for retention to remove the older local file"
    wait(lambda: not _exists(first["filename"]), "only one local backup file", 30)


def test_PRVB_05(bench):
    """Delete backups from two S3 storages only when the S3 files are selected."""
    first, one = _valid_storage(bench)
    second, two = _valid_storage(bench)
    route, _ = _database(bench)
    schedule = _schedule(bench, route, save_s3=True, s3_storage_uuids=[first, second])
    kept = _finished(bench, schedule)
    bench.step = "Run a second backup"
    bench.api("PATCH", schedule, 200, {"backup_now": True})
    removed = _finished(bench, schedule, [kept["uuid"]])
    for bucket in (one, two):
        check(len(_keys(bucket)) == 2, "A backup is missing from one of the two storages")
    bench.step = "Delete one backup and keep its S3 files"
    bench.api("DELETE", f"{schedule}/executions/{kept['uuid']}?delete_s3=false")
    check(not _exists(kept["filename"]), "The local file of the deleted backup still exists")
    for bucket in (one, two):
        check(len(_keys(bucket)) == 2, "An S3 file was deleted although it was not selected")
    bench.step = "Delete one backup together with its S3 files"
    bench.api("DELETE", f"{schedule}/executions/{removed['uuid']}?delete_s3=true")
    for bucket in (one, two):
        check(_keys(bucket) == [kept["filename"].lstrip("/")], "The selected S3 file was not the one deleted")


def test_PRVB_06(bench):
    """Keep only the newest database backup on S3 while local backups remain."""
    storage, bucket = _valid_storage(bench)
    route, _ = _database(bench)
    schedule = _schedule(bench, route, save_s3=True, s3_storage_uuid=storage,
                         database_backup_retention_amount_s3=1)
    first = _finished(bench, schedule)
    bench.step = "Run a second backup"
    bench.api("PATCH", schedule, 200, {"backup_now": True})
    second = _finished(bench, schedule, [first["uuid"]])
    bench.step = "Wait for S3 retention"
    wait(lambda: _keys(bucket) == [second["filename"].lstrip("/")], "only the newest S3 object", 60)
    check(_exists(first["filename"]) and _exists(second["filename"]), "S3 retention removed a local backup")


def test_PRVB_07(bench):
    """Back up application data to S3 while the application is stopped and start it again."""
    storage, bucket = _valid_storage(bench)
    filename, text = "été report (1) $x.txt", "Été à Lyon"
    path, container = _app_volume(bench, filename, text)
    _volume_schedule(bench, path, storage, stop_during_backup=True)
    row = _volume_run(bench, path)
    _restarted(bench, container)
    data = _object(bucket, row["filename"])
    check(_members(data).get(filename) == text.encode(), "The S3 archive does not hold the volume file")
    check(_exists(row["filename"]), "The local volume archive is missing")


def test_PRVB_08(bench):
    """Keep a volume backup only on S3 when local backups are off."""
    storage, bucket = _valid_storage(bench)
    path, _ = _app_volume(bench, "kept.txt", "bench-volume-data")
    _volume_schedule(bench, path, storage, disable_local_backup=True)
    row = _volume_run(bench, path)
    check(_members(_object(bucket, row["filename"])).get("kept.txt") == b"bench-volume-data",
          "The S3 archive does not hold the volume file")
    check(not _exists(row["filename"]), "The local volume archive was kept")


def test_PRVB_09(bench):
    """Apply local and S3 retention to the volume backups of a service."""
    storage, bucket = _valid_storage(bench)
    compose = (f"services:\n  web:\n    image: {IDLE}\n    command: sleep 86400\n    init: true\n"
               "    volumes:\n      - bench-data:/bench-data\nvolumes:\n  bench-data:\n")
    route, (container,) = service(bench, compose, "web")
    docker("exec", container["Id"], "sh", "-c", "echo bench-service-data > /bench-data/kept.txt")
    path = _volume(bench, route, "/bench-data")
    _volume_schedule(bench, path, storage, retention_amount_locally=1, retention_amount_s3=1)
    first = _volume_run(bench, path)
    second = _volume_run(bench, path)
    bench.step = "Wait for retention to keep one backup"
    wait(lambda: [row["uuid"] for row in _rows(bench, path)] == [second["uuid"]], "one execution", 60)
    check(_keys(bucket) == [second["filename"].lstrip("/")], "S3 does not hold only the newest archive")
    check(not _exists(first["filename"]) and _exists(second["filename"]),
          "The server does not hold only the newest archive")
    check(_members(_object(bucket, second["filename"])).get("kept.txt") == b"bench-service-data\n",
          "The S3 archive does not hold the service file")


def test_PRVB_10(bench):
    """Back up a stopped database volume to S3 and start the database again."""
    storage, bucket = _valid_storage(bench)
    route, container = _database(bench)
    path = _volume(bench, route, "/var/lib/postgresql/data")
    before = inspect(container)
    _volume_schedule(bench, path, storage, stop_during_backup=True)
    row = _volume_run(bench, path)
    _restarted(bench, before)
    healthy(container)
    check("PG_VERSION" in _members(_object(bucket, row["filename"])), "The archive is not the database volume")
