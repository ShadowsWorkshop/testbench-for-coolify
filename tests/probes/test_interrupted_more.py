"""Check user-visible recovery paths on disposable GitHub-hosted runners."""
import re
import subprocess
import time

import httpx
import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import create, encoded, queue, set_marker
from ..running import host, inspect, proxy
from .test_copies import _mv_clone, _mv_running_status
from .test_interrupted_work import _api_ready, _container_state, _php_observation, _runner, _say
from .test_running_parts import _web
from .test_runtime_settings import _app, _deploy, _http
from .test_volume_restore import _history, _schedule, _start

ACTIVE = {"queued", "pending", "in_progress", "running"}


def _restart(bench, seconds):
    _runner()
    bench.step = "Restart Coolify with the fixture operation held at its checkpoint"
    docker("restart", "-t", str(seconds), "coolify")
    _api_ready(bench, timeout=60)


def _pause_named(container):
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        row = inspect(container)
        if row and row["State"]["Running"]:
            try:
                docker("pause", row["Id"])
                return row["Id"]
            except subprocess.CalledProcessError:
                pass
        time.sleep(0.15)
    raise CheckFailed("The archive helper could not be paused while it owned the volume operation")


def _unpause(container):
    if (row := inspect(container)) and row["State"]["Paused"]:
        docker("unpause", container)


def _write_fixture(row, mount, marker):
    docker("exec", row["Id"], "sh", "-ec",
           'mkdir -p "$1/files"; printf "%s" "$2" > "$1/recovery-marker"; '
           'for i in $(seq 1 12000); do : > "$1/files/$i"; done', "fixture", mount, marker)


def _has_marker(row, marker):
    try:
        return docker("exec", row["Id"], "cat", "/probe/recovery-marker") == marker
    except subprocess.CalledProcessError:
        return False


def _volume_app(bench):
    host(bench)
    _, app, _, _ = create(bench)
    route = "applications/" + app
    bench.api("POST", route + "/storages", 201,
              {"type": "persistent", "name": name(), "mount_path": "/probe"})
    return route, _deploy(bench, route)


def _volume_service(bench):
    server = host(bench)
    project = bench.project()
    compose = "services:\n" + _web("web", name(), "    volumes:\n      - probe:/probe\n") + "volumes:\n  probe:\n"
    data = dict(project_uuid=project, environment_name="production", server_uuid=server,
                name=name(), docker_compose_raw=encoded(compose))
    uuid = bench.api("POST", "services", 201, data)["uuid"]
    route = "services/" + uuid
    bench.api("POST", route + "/start", 200, {})

    def running():
        row = inspect("web-" + uuid)
        return row if row and row["State"]["Running"] else None

    return route, wait(running, "the service volume user", 40)


def _backup_row(bench, schedule, execution):
    return next((row for row in _history(bench, schedule) if row["uuid"] == execution), None)


def _volume_lock(execution):
    check(re.fullmatch(r"[a-zA-Z0-9-]+", execution), "Unexpected fixture execution identifier")
    return _php_observation(
        rf"$x=\App\Models\ScheduledVolumeBackupExecution::where('uuid','{execution}')->firstOrFail(); "
        r"$cache=\Illuminate\Support\Facades\Cache::getStore(); "
        r"$key=$cache->getPrefix().\App\Jobs\VolumeBackupJob::lockKey($x->scheduled_volume_backup_id); "
        r'echo "PRRT ".json_encode(["ttl"=>$cache->lockConnection()->ttl($key),'
        r'"pending"=>(bool)$x->stop_recovery_pending]).PHP_EOL;')


def _volume_backup(bench, capsys, stop):
    _runner()
    route, row = _volume_app(bench)
    marker = name()
    _write_fixture(row, "/probe", marker)
    docker("exec", row["Id"], "dd", "if=/dev/urandom", "of=/probe/archive-fixture", "bs=1M", "count=32")
    schedule = _schedule(bench, route, "/probe", stop=stop)
    execution = _start(bench, schedule)
    bench.step = "Hold the backup after it starts archiving the real fixture volume"
    helper = _pause_named("volume-backup-" + execution)
    try:
        current = _backup_row(bench, schedule, execution)
        check(current and current["status"] == "running", "The archive did not have a running execution")
        if stop:
            source = inspect(row["Id"])
            check(source and not source["State"]["Running"], "The backup did not stop the original volume user")
        _restart(bench, seconds=0)
    finally:
        _unpause(helper)
    bench.step = "Read whether a retry starts and whether the interrupted execution settles"
    reply = bench.http.post(schedule + "/run", json={})
    retry = reply.json().get("execution_uuid") if reply.status_code == 200 else None
    _say(capsys, f"Retry HTTP {reply.status_code}; new execution key returned={bool(retry)}.")
    settled = ""
    started = time.monotonic()
    for seconds in range(0, 106, 15):
        time.sleep(max(0, started + seconds - time.monotonic()))
        original = _backup_row(bench, schedule, execution) or {}
        new = (_backup_row(bench, schedule, retry) if retry else None) or {}
        state = _container_state(row["Id"])
        lock = _volume_lock(execution) if bench.php and original else {}
        settled = (f"{seconds}s: original={original.get('status', 'absent')}, "
                   f"retry={new.get('status', 'absent')}, volume user={state}, lock={lock}")
        _say(capsys, settled)
        if original.get("status") in ("success", "failed") and state == "running":
            break
    check(original.get("status") in ("success", "failed"), "The interrupted volume backup did not end. " + settled)
    if stop:
        check(state == "running", "The original volume user did not come back. " + settled)
    if new.get("status") not in ("running", "success"):
        time.sleep(5)
        retry = _start(bench, schedule)
    bench.step = "Wait for a fresh backup after the interrupted execution has settled"

    def succeeded():
        current = _backup_row(bench, schedule, retry)
        if not current:
            return False
        check(current["status"] != "failed", "The new backup failed after recovery")
        return current["status"] == "success"

    wait(succeeded, "a successful backup after recovery", 45)
    check(_has_marker(row, marker), "The volume marker changed during backup recovery")


def test_PRRT_68(bench, capsys):
    """Finish an interrupted live volume backup record and allow another backup."""
    _volume_backup(bench, capsys, stop=False)


def test_PRRT_69(bench, capsys):
    """Bring back the stopped volume user and allow another backup after an interrupted archive."""
    _volume_backup(bench, capsys, stop=True)


def _running_app_rows(app):
    ids = docker("ps", "-q", "--filter", f"label=coolify.applicationUuid={app}").splitlines()
    return [row for cid in ids if (row := inspect(cid)) and row["State"]["Running"]]


def test_PRRT_70(bench, capsys):
    """Converge on one live release after Coolify stops during the rolling drain."""
    _runner()
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    route, original, old = _app(bench, domains="http://" + hostname, health_check_enabled=True,
                                rolling_update_drain_seconds=90)
    _http(bench, hostname, original)
    app = route.split("/")[1]
    updated = name()
    set_marker(bench, app, updated)
    job = queue(bench, app)
    bench.step = "Observe both generations with the replacement already healthy"

    def draining():
        if bench.api("GET", "deployments/" + job)["status"] not in ACTIVE:
            return None
        rows = _running_app_rows(app)
        if len(rows) == 2 and old["Id"] in {row["Id"] for row in rows}:
            return next((row for row in rows if row["Id"] != old["Id"]
                         and row["State"].get("Health", {}).get("Status") == "healthy"), None)
        return None

    replacement = wait(draining, "old and healthy replacement containers during the drain", 45)
    _restart(bench, seconds=0)
    bench.step = "Check runtime reconciliation after the interrupted rolling update"
    started = time.monotonic()
    detail = ""
    for seconds in range(0, 91, 10):
        time.sleep(max(0, started + seconds - time.monotonic()))
        status = bench.api("GET", "deployments/" + job)["status"]
        rows = _running_app_rows(app)
        release = {old["Id"]: "old", replacement["Id"]: "replacement"}
        live = [release.get(row["Id"], "unexpected") for row in rows]
        try:
            response = httpx.get("http://127.0.0.1/", headers={"Host": hostname}, timeout=2, trust_env=False)
            http = response.status_code
            served = {original: "old", updated: "replacement"}.get(response.text, "other")
        except httpx.TransportError:
            http, served = "unavailable", "none"
        detail = f"{seconds}s: deployment={status}, running releases={live}, HTTP={http}, response={served}"
        _say(capsys, detail)
        expected = "replacement" if status == "finished" else "old"
        if status not in ACTIVE and live == [expected] and http == 200 and served == expected:
            return
    check(False, "The proxy and containers did not converge on the terminal deployment result. " + detail)


def _pause_clone(volume):
    deadline = time.monotonic() + 35
    while time.monotonic() < deadline:
        for cid in docker("ps", "-q", "--filter", f"volume={volume}").splitlines():
            row = inspect(cid)
            if not row or not any(mount.get("Name") == volume and mount["Destination"] == "/source"
                                  for mount in row["Mounts"]):
                continue
            try:
                docker("pause", cid)
                return cid
            except subprocess.CalledProcessError:
                pass
        time.sleep(0.15)
    raise CheckFailed("The local volume copy helper could not be paused")


def _cloned_source(bench, capsys, kind):
    _runner()
    if bench.php:
        pytest.skip("This checks Go's recovery work queued by the outgoing worker")
    if kind == "service":
        route, row = _volume_service(bench)
    else:
        route, row = _volume_app(bench)
    marker = name()
    _write_fixture(row, "/probe", marker)
    _mv_running_status(bench, route)
    volume = next((mount.get("Name") for mount in row["Mounts"] if mount["Destination"] == "/probe"), None)
    check(volume, "The selected fixture volume does not exist")
    clone = _mv_clone(bench, route)
    bench.step = "Pause the clone copy while the source is stopped"
    copier = _pause_clone(volume)
    try:
        check(_container_state(row["Id"]) in ("exited", "absent"), "The source was still running after the copy started")
        _restart(bench, seconds=15)
    finally:
        _unpause(copier)
    bench.step = "Observe whether the queued recovery brings the original resource back"
    started = time.monotonic()
    detail = ""
    for seconds in range(0, 151, 15):
        time.sleep(max(0, started + seconds - time.monotonic()))
        saved = bench.api("GET", route).get("status")
        copied = bench.api("GET", clone).get("status")
        if kind == "service":
            current = [found] if (found := inspect(row["Name"].lstrip("/"))) and found["State"]["Running"] else []
        else:
            current = _running_app_rows(route.split("/")[1])
        detail = f"{seconds}s: source API={saved}, source running={len(current)}, clone API={copied}"
        _say(capsys, detail)
        if len(current) == 1 and _has_marker(current[0], marker):
            return
    check(False, "The source did not return with its original volume data. " + detail)


def test_PRRT_71(bench, capsys):
    """Restore a Go application when Coolify restarts during its volume clone."""
    _cloned_source(bench, capsys, kind="application")


def test_PRRT_72(bench, capsys):
    """Restore a Go service when Coolify restarts during its volume clone."""
    _cloned_source(bench, capsys, kind="service")
