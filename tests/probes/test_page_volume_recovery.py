"""Install as tests/probes/test_page_volume_recovery.py. The existing volume probes supply helpers."""

import json
import os
import re
import subprocess
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx

from ..bench import BASE, CheckFailed, check, docker, name, wait
from ..running import inspect, service
from . import test_running_backups as files
from . import test_storage_backups as s3
from . import test_volume_restore as volumes
from .test_copies import _mv_get_file, _mv_put_file
from .test_service_databases import _sql


def _backup(bench, path):
    run = volumes._start(bench, path)
    bench.step = "Wait for the archive and cleanup to finish"
    row = volumes._execution(bench, path, run)
    check(row["status"] == "success", "The volume backup failed")
    return row


def _read(row):
    path = files._backup_file(row, "volumes")
    return files._host_output("cat", "--", path)


def _restore_file(bench, app, archive, marker):
    # Coolify provides an archive. Unpack only our saved application data.
    bench.step = "Restore the missing file into the running application"
    check(s3._members(archive) == {"marker": marker.encode()}, "The archive lacks the original file")
    result = subprocess.run(["docker", "exec", "-i", app["Id"], "tar", "-xzf", "-", "-C", "/probe"],
                            input=archive, capture_output=True, timeout=15)
    check(result.returncode == 0 and _mv_get_file(app) == marker, "The application cannot read the restored file")
    check(docker("exec", app["Id"], "cat", "/other/marker") == "other", "Recovery changed the other volume")
    check(docker("exec", app["Id"], "redis-cli", "PING") == "PONG", "The application stopped responding")


def _application(bench):
    route, app = volumes._app(bench)
    bench.step = "Write different files with the same name in two application volumes"
    marker = name()
    _mv_put_file(app, marker)
    docker("exec", app["Id"], "sh", "-ec", "printf other > /other/marker")
    return app, s3._volume(bench, route, "/probe"), marker


def _identifier(value):
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", value), "Unexpected fixture ID")
    return value


def test_PRSJ_26(bench):
    """Keep the last good archive when the user disables a waiting backup after deleting a file."""
    app, path, marker = _application(bench)
    settings = dict(frequency="0 0 * * *", enabled=False, save_s3=False, retention_amount_locally=1)
    schedule = bench.api("PUT", path, 201, settings)
    good = _backup(bench, path)
    check(s3._members(_read(good)) == {"marker": marker.encode()}, "The initial file was not saved")
    schedule_id = _identifier(schedule["uuid"])
    query = ("SELECT d.status FROM scheduled_job_deliveries d JOIN scheduled_volume_backups b "
             "ON b.id=d.resource_id WHERE d.job_type='volume-backup' "
             f"AND b.uuid='{schedule_id}' ORDER BY d.id DESC LIMIT 1")

    # Hold the worker only to reproduce a busy queue. Both versions provide these commands.
    cli = ("exec", "coolify", "php", "artisan") if bench.php else ("exec", "coolify", "coolify")
    bench.step = "Let the hourly backup wait in the queue"
    try:
        docker(*cli, "horizon:pause")
        time.sleep(4)  # The supervisors check the pause asynchronously.
        settings.update(frequency=f"{time.gmtime().tm_min} * * * *", enabled=True)
        bench.api("PUT", path, 200, settings)
        docker(*cli, "scheduled:dispatch", "--type=volume-backups")
        check(_sql(query) == "enqueued", "The hourly backup was not waiting")
        bench.step = "Delete a file and turn off the schedule before the worker starts"
        docker("exec", app["Id"], "rm", "/probe/marker")
        settings["enabled"] = False
        disabled = bench.api("PUT", path, 200, settings)
        check(disabled["enabled"] is False and disabled["uuid"] == schedule_id, "The schedule stayed enabled")
        check(disabled["retention_amount_locally"] == 1, "The archive limit changed")
        check([row["uuid"] for row in volumes._history(bench, path)] == [good["uuid"]],
              "The next backup already started")
    finally:
        docker(*cli, "horizon:continue")

    bench.step = "Check whether the waiting job replaced the only good archive"
    # Completed deliveries disappear. A skipped or failed delivery keeps its status.
    wait(lambda: _sql(query) in ("", "skipped", "failed"), "the queued backup to finish or skip", 35)
    check(_sql(query) != "failed", "The queued backup failed after the schedule was disabled")
    rows = volumes._history(bench, path)
    if not files._file_exists(good["filename"]):
        replacements = [r for r in rows if r["uuid"] != good["uuid"] and r["status"] == "success"]
        check(len(replacements) == 1,
              "The last good archive disappeared after disabling the schedule")
        check("marker" in s3._members(_read(replacements[0])),
              "The disabled job replaced the only good archive with one missing the deleted file")
        raise CheckFailed("The disabled job removed the original archive")
    _restore_file(bench, app, _read(good), marker)
    check([row["uuid"] for row in rows] == [good["uuid"]], "An extra backup ran while disabled")
    bench.step = "Enable the same schedule again and save the recovered file"
    settings.update(enabled=True, frequency=f"{(time.gmtime().tm_min + 30) % 60} * * * *")
    enabled = bench.api("PUT", path, 200, settings)
    check(enabled["enabled"] and enabled["uuid"] == schedule_id, "Re-enabling replaced the schedule")
    latest = _backup(bench, path)
    check(s3._members(_read(latest)) == {"marker": marker.encode()}, "The recovered file was not saved")
    bench.api("PUT", path, 200, dict(settings, enabled=False))


# This worker commits its last pending edit on a normal stop.
WRITER = """import signal
from pathlib import Path
def finish(*args):
    Path('/queue/order').write_text('saved')
    raise SystemExit(0)
signal.signal(signal.SIGTERM, finish)
Path('/tmp/ready').write_text('ready')
signal.pause()
"""


def test_PRSJ_27(bench):
    """Include a worker's final edit when stopping containers to archive a shared directory."""
    compose = f"""services:
  library:
    image: {volumes.IDLE}
    command: ["sleep", "86400"]
    init: true
    volumes:
      - ./documents:/library
  writer:
    image: {volumes.IDLE}
    command: {json.dumps(["python", "-c", WRITER])}
    init: true
    volumes:
      - ./documents/orders:/queue
"""
    route, (main, worker) = service(bench, compose, "library", "writer")
    bench.step = "Confirm the writer uses a subfolder and saves the order on shutdown"

    def ready():
        return volumes._exec_text(worker["Id"], "cat", "/tmp/ready") == "ready"

    wait(ready, "the writer to start", 20)
    docker("exec", worker["Id"], "rm", "/tmp/ready")
    docker("restart", worker["Id"])
    wait(ready, "the writer to restart", 20)
    check(docker("exec", main["Id"], "cat", "/library/orders/order") == "saved",
          "The control restart did not save the order in the shared folder")
    writer_start = inspect(worker["Id"])["State"]["StartedAt"]
    docker("exec", worker["Id"], "sh", "-ec", "printf draft > /queue/order")
    check(docker("exec", main["Id"], "cat", "/library/orders/order") == "draft",
          "The writer does not share the archived directory")
    path = volumes._schedule(bench, route, "/library", directory=True, stop=True)
    saved = _backup(bench, path)
    volumes._restarted(bench, main)
    bench.step = "Recover the orders in a separate folder and read the last edit"
    worker_now = inspect(worker["Id"])
    check(worker_now and worker_now["State"]["Running"], "The writer did not come back online")
    result = subprocess.run(["docker", "exec", "-i", main["Id"], "sh", "-ec",
                             "mkdir /tmp/recovered && tar -xzf - -C /tmp/recovered && cat /tmp/recovered/orders/order"],
                            input=_read(saved), capture_output=True, timeout=15)
    check(result.returncode == 0, "Recovery did not produce the saved order")
    if worker_now["State"]["StartedAt"] == writer_start:
        check(result.stdout != b"draft", "The writer stayed online and recovery returned the unfinished order")
        raise CheckFailed("The archive left the writer running")
    check(result.stdout == b"saved", "Recovery missed the edit made on shutdown")


def _download(page, row, buckets):
    # The dashboard link needs the numeric record ID. The public history supplies its UUID.
    uid = _identifier(row["uuid"])
    record = _sql(f"SELECT id FROM scheduled_volume_backup_executions WHERE uuid='{uid}'")
    check(record.isdigit(), "No matching volume history record")
    response = page.request.get(f"{BASE}/download/volume-backup/{record}", max_redirects=0, timeout=20000)
    if response.status not in (301, 302, 303, 307, 308):
        return response.status, response.body(), None

    # Accept only the test MinIO link for this archive. Keep the browser login in Coolify.
    link = response.headers.get("location", "")
    url = urlsplit(link)
    check(url.scheme == "http" and url.netloc == f"{s3.ADDRESS}:{s3.PORT}",
          "The download did not select the test storage")
    bucket = next((b for b in buckets if url.path == "/" + b + row["filename"]), None)
    check(bucket, "The download selected an unexpected object")
    try:
        local = url._replace(netloc=f"127.0.0.1:{s3.PORT}").geturl()
        result = httpx.get(local, headers={"Host": url.netloc}, timeout=15, follow_redirects=False, trust_env=False)
    except httpx.HTTPError:
        raise CheckFailed("The runner could not read the test storage download") from None
    return result.status_code, result.content, bucket


def _stored(bench, page, *, local=False, mirror=False):
    app, path, marker = _application(bench)
    primary, bucket = s3._valid_storage(bench)
    ids, buckets = [primary], [bucket]
    if mirror:
        second, other = s3._valid_storage(bench)
        ids.append(second)
        buckets.append(other)
    bench.step = "Save the volume schedule with the selected copies"
    bench.api("PUT", path, 201, dict(frequency=s3.FREQUENCY, enabled=False, save_s3=True,
                                     s3_storage_uuids=ids, disable_local_backup=not local))
    row = _backup(bench, path)
    bench.step = "Compare all copies and test the dashboard download before the mistake"
    filename = volumes._archive_path(row["filename"])
    check(row["s3_uploaded"] and row["local_storage_deleted"] == (not local),
          "The backup did not report the requested copies")
    check(files._file_exists(filename) == local, "The local archive does not match the setting")
    original = s3._object(bucket, filename)
    check(len(original) == row["size"] and s3._members(original) == {"marker": marker.encode()},
          "S3 did not receive the original file")
    if mirror:
        check(s3._object(other, filename) == original, "The second destination did not receive the same archive")
    if local:
        check(_read(row) == original, "The local and S3 archives differ before the mistake")
    status, data, selected = _download(page, row, buckets)
    check(status == 200 and data == original, f"The initial download failed or differed, HTTP {status}")
    check((selected is None) == local, "The initial download used an unexpected copy")
    if mirror and selected != bucket:
        buckets.reverse()
        ids.reverse()
    return app, marker, row, ids[0], buckets


def _recover(bench, page, app, marker, row, buckets, good, failure):
    # Prove the surviving file can restore the application even if Download fails.
    bench.step = "Delete the application file and use Download on its backup record"
    docker("exec", app["Id"], "rm", "/probe/marker")
    status, data, _ = _download(page, row, buckets)
    usable = status == 200 and data == good
    _restore_file(bench, app, data if usable else good, marker)
    bench.step = "Compare Download with the working S3 recovery"
    counts = f"received {len(data)} of {len(good)} bytes" if status == 200 else "no archive"
    check(usable, f"{failure}, HTTP {status}, {counts}. The S3 copy restored the file")


def test_PRSJ_28(bench, page):
    """Download the surviving S3 copy after the first bucket expires its archive."""
    app, marker, row, _, buckets = _stored(bench, page, mirror=True)
    first, second = buckets
    bench.step = "Expire just the object selected by the first download"
    filename = row["filename"]
    response = s3._s3("DELETE", "/" + first + filename)
    check(response.status_code in (200, 204) and filename.lstrip("/") not in s3._keys(first),
          "The first object did not expire")
    good = s3._object(second, filename)
    _recover(bench, page, app, marker, row, buckets, good, "Download missed the surviving second copy")


def test_PRSJ_29(bench, page):
    """Recover from S3 when the local volume archive has become shorter than its recorded size."""
    app, marker, row, _, buckets = _stored(bench, page, local=True)
    bench.step = "Simulate a disk copy that stopped halfway through this test archive"
    path = volumes._archive_path(row["filename"])
    files._host_output("truncate", "-s", str(row["size"] // 2), "--", path)
    check(0 < files._size(path) < row["size"], "The local archive did not become shorter")
    good = s3._object(buckets[0], path)
    _recover(bench, page, app, marker, row, buckets, good, "Download did not return the complete archive")


def test_PRSJ_30(bench, page):
    """Keep the older volume backup downloadable when switching a saved S3 storage to another bucket."""
    app, marker, row, storage, buckets = _stored(bench, page)
    bench.step = "Change the destination to another working bucket on the same storage"
    new = name()
    check(s3._s3("PUT", "/" + new).status_code == 200, "The new test bucket is unavailable")
    route = "s3-storages/" + storage
    changed = bench.http.patch(route, json={"bucket": new})
    check(changed.status_code in (200, 409, 422), f"Unexpected storage update HTTP {changed.status_code}")
    if changed.status_code == 200:
        check(bench.api("POST", route + "/validate", 200, {}).get("valid") is True,
              "The new bucket did not validate")
        check(bench.api("GET", route)["bucket"] == new, "The storage did not save the new bucket")
        buckets.append(new)
    good = s3._object(buckets[0], row["filename"])
    _recover(bench, page, app, marker, row, buckets, good, "Download lost track of the original bucket")


def test_PRSJ_31(bench):
    """Recover a document's file tags along with its name, contents and mode."""
    route, (docs,) = service(bench, f"""services:
  docs:
    image: {volumes.IDLE}
    command: ["sleep", "86400"]
    init: true
    volumes:
      - ./documents:/documents
""", "docs")
    bench.step = "Tag a document in the service folder"
    filename = "März report.txt"
    docker("exec", docs["Id"], "python", "-c", """
import os, sys
from pathlib import Path
p = Path('/documents') / sys.argv[1]
p.write_bytes(b'report')
p.chmod(0o640)
os.setxattr(p, 'user.xdg.tags', b'invoice,paid')
""", filename)
    source = next((m["Source"] for m in docs["Mounts"]
                   if m["Destination"] == "/documents" and m["Type"] == "bind"), None)
    check(source, "The service did not mount its document folder")

    def tags(archive):
        with TemporaryDirectory() as target:
            result = subprocess.run(["tar", "--xattrs", "-xzf", "-", "-C", target],
                                    input=archive, capture_output=True, timeout=15)
            document = Path(target) / filename
            check(result.returncode == 0 and document.is_file(), "The document did not recover under its name")
            check(document.read_bytes() == b"report", "The document contents changed")
            check(document.stat().st_mode & 0o777 == 0o640, "The document mode changed")
            if "user.xdg.tags" in os.listxattr(document):
                return os.getxattr(document, "user.xdg.tags")

    bench.step = "Confirm that this filesystem and restore command keep file tags"
    control = files._host_output("tar", "--xattrs", "-czf", "-", "-C", source, ".")
    check(tags(control) == b"invoice,paid", "The control archive could not restore the tags")
    path = volumes._schedule(bench, route, "/documents", directory=True)
    row = _backup(bench, path)
    bench.step = "Delete the document and recover it into an empty folder"
    docker("exec", docs["Id"], "rm", "/documents/" + filename)
    check(tags(_read(row)) == b"invoice,paid", "The document came back without its original file tags")
