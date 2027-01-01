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
from .test_queue import _held, _one_build
from .test_running_releases import (DATA, PR, completed, deploy_release, live_release, mounts, prepare,
                                    preview, release_ids, request_release, serves_in_container, storage)
from .test_running_parts import _web
from .test_runtime_settings import HTTP_HEALTH, _app, _deploy, _http, _save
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


def _armed_rollout(bench, drain=90):
    _runner()
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    route, original, old = _app(bench, domains="http://" + hostname, health_check_enabled=True,
                                rolling_update_drain_seconds=drain)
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
    return route, hostname, original, updated, old, replacement, job


def test_PRRT_70(bench, capsys):
    """Converge on one live release after Coolify stops during the rolling drain."""
    route, hostname, original, updated, old, replacement, job = _armed_rollout(bench)
    app = route.split("/")[1]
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
    if bench.php and kind == "application":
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
    """Restore a service when Coolify restarts during its volume clone."""
    _cloned_source(bench, capsys, kind="service")


def _domain_answer(hostname, markers):
    try:
        reply = httpx.get("http://127.0.0.1/", headers={"Host": hostname}, timeout=2, trust_env=False)
        return reply.status_code, markers.get(reply.text, "other")
    except httpx.TransportError:
        return "unavailable", "none"


def _container_names(app):
    return docker("ps", "-a", "--filter", f"label=coolify.applicationUuid={app}",
                  "--format", "{{.Names}}").splitlines()


def test_PRRT_73(bench, capsys):
    """Remove both previous containers when deploying after an interrupted rolling update."""
    route, hostname, original, updated, old, replacement, interrupted = _armed_rollout(bench)
    app = route.split("/")[1]
    _restart(bench, seconds=0)
    bench.step = "Read both previous container names and the domain before deploying again"
    wait(lambda: bench.api("GET", "deployments/" + interrupted)["status"] not in ACTIVE,
         "the interrupted deployment to settle", 45)
    previous = {row["Name"].lstrip("/") for row in (old, replacement)}
    markers = {original: "original", updated: "interrupted replacement"}
    _say(capsys, f"Before retry: containers={_container_names(app)}, domain={_domain_answer(hostname, markers)}")
    final = name()
    markers[final] = "retry release"
    _save(bench, route, rolling_update_drain_seconds=0)
    set_marker(bench, app, final)
    retry = queue(bench, app)
    bench.step = "Check the next deployment, old container names and actual HTTP replies"
    latest = ""

    def converged():
        nonlocal latest
        status = bench.api("GET", "deployments/" + retry)["status"]
        names = _container_names(app)
        answers = [_domain_answer(hostname, markers) for _ in range(3)]
        latest = f"retry={status}, containers={names}, domain replies={answers}"
        _say(capsys, latest)
        check(status in ACTIVE | {"finished"}, "The retry ended without success. " + latest)
        return status == "finished" and len(names) == 1 and not previous.intersection(names) and all(
            answer == (200, "retry release") for answer in answers)

    try:
        wait(converged, "only the new release to remain after deploying again", 70)
    except CheckFailed as error:
        if str(error).startswith("Expected only the new release"):
            raise CheckFailed("The retry did not remove both previous releases. " + latest) from None
        raise


def _cancel(bench, job):
    bench.step = "Cancel the active deployment through the API"
    bench.api("POST", f"deployments/{job}/cancel", 200, {})
    check(bench.api("GET", "deployments/" + job)["status"] == "cancelled-by-user",
          "The API did not record the accepted cancellation")


def test_PRRT_74(bench, capsys):
    """Keep the original release after cancelling a healthy rolling replacement during its drain."""
    route, hostname, original, updated, old, replacement, job = _armed_rollout(bench, drain=35)
    app = route.split("/")[1]
    _cancel(bench, job)
    bench.step = "Check the live release after the original drain would have ended"
    time.sleep(40)
    running = _running_app_rows(app)
    answers = [_domain_answer(hostname, {original: "original", updated: "cancelled replacement"}) for _ in range(4)]
    detail = f"containers={_container_names(app)}, domain replies={answers}"
    _say(capsys, detail)
    check([row["Id"] for row in running] == [old["Id"]] and inspect(replacement["Id"]) is None
          and all(reply == (200, "original") for reply in answers),
          "Cancelling the rolling update did not restore the original release. " + detail)


def test_PRRT_75(bench, capsys):
    """Remove a cancelled first release even if its waiting health check can then pass."""
    _runner()
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    host(bench)
    _, app, _, marker = create(bench)
    route = "applications/" + app
    _save(bench, route, **(HTTP_HEALTH | {"health_check_path": "/prrt-ready",
                                        "health_check_start_period": 30,
                                        "domains": "http://" + hostname}))
    job = queue(bench, app)
    bench.step = "Find the first release while its health check is waiting"

    def candidate():
        if bench.api("GET", "deployments/" + job)["status"] not in ACTIVE:
            return None
        return next((row for row in _running_app_rows(app)
                     if row["State"].get("Health", {}).get("Status") == "starting"), None)

    row = wait(candidate, "the active first deployment's waiting container", 45)
    _cancel(bench, job)
    # The app can become ready independently of Coolify. A cancelled release must still not be promoted.
    if inspect(row["Id"]):
        try:
            docker("exec", row["Id"], "touch", "/tmp/prrt-ready")
        except subprocess.CalledProcessError:
            pass
    bench.step = "Check that the cancelled first release stays absent"
    time.sleep(40)
    reply = _domain_answer(hostname, {marker: "cancelled release"})
    detail = f"containers={_container_names(app)}, domain reply={reply}"
    _say(capsys, detail)
    check(not _running_app_rows(app) and reply[1] != "cancelled release",
          "The cancelled first release stayed live after its health check could pass. " + detail)


def test_PRRT_76(bench, capsys):
    """Stop a running pre-deployment hook when the user cancels the deployment."""
    _runner()
    route, _, old = _app(bench, health_check_enabled=True)
    app = route.split("/")[1]
    command = ("touch /tmp/prrt-hook-started; for i in $(seq 1 40); do "
               "if test -f /tmp/prrt-hook-go; then printf 'ran' > /tmp/prrt-hook-effect; exit 0; fi; "
               "sleep 0.5; done")
    _save(bench, route, pre_deployment_command=command)
    job = queue(bench, app)
    bench.step = "Observe the pre-deployment hook waiting in the running application"

    def exists(path):
        try:
            docker("exec", old["Id"], "test", "-f", path)
            return True
        except subprocess.CalledProcessError:
            return False

    wait(lambda: exists("/tmp/prrt-hook-started"), "the pre-deployment hook checkpoint", 35)
    _cancel(bench, job)
    docker("exec", old["Id"], "touch", "/tmp/prrt-hook-go")
    bench.step = "Check that the old container remains and the cancelled hook cannot write its file"
    time.sleep(8)
    wrote = exists("/tmp/prrt-hook-effect")
    _say(capsys, f"Hook wrote after cancel={wrote}, containers={_container_names(app)}")
    check(not wrote and [row["Id"] for row in _running_app_rows(app)] == [old["Id"]],
          "The pre-deployment hook still wrote to the running application after cancellation")


def test_PRRT_77(bench, capsys):
    """Delete a preview with a queued redeploy without leaving its container or volume behind."""
    _runner()
    app, production_marker = prepare(bench)
    storage(bench, app)
    _save(bench, "applications/" + app, is_preview_deployments_enabled=True)
    production = deploy_release(bench, app)
    bench.api("PATCH", f"applications/{app}/envs", 201,
              {"key": "TEST_MARKER", "value": name(), "is_preview": True,
               "is_runtime": True, "is_buildtime": False})
    opened = preview(bench, app, "1")
    completed(bench, opened["deployment_uuid"])
    old_preview = live_release(bench, app, PR)
    volume = mounts(old_preview).get(DATA, {}).get("Name")
    prod_volume = mounts(production).get(DATA, {}).get("Name")
    check(volume and prod_volume and volume != prod_volume, "The preview does not use a separate fixture volume")
    with _one_build(bench) as started:
        _, blocker = _held(bench, started, seconds=35)
        queued = request_release(bench, app, pull_request_id=PR)
        started.append(queued)
        check(bench.api("GET", "deployments/" + queued)["status"] == "queued",
              "The preview redeploy did not wait behind the other build")
        bench.step = "Delete the preview before its queued deployment can start"
        endpoint = f"applications/{app}/previews/{PR}"
        bench.api("DELETE", endpoint, 200, {})
        completed(bench, blocker)
        bench.step = "Verify the removed preview stays gone after the server queue advances"
        last = ""

        def removed():
            nonlocal last
            status = bench.api("GET", "deployments/" + queued)["status"]
            listed = bench.http.get(endpoint).status_code
            containers = release_ids(app, PR, all_states=True)
            volumes = set(docker("volume", "ls", "-q").splitlines())
            last = (f"preview API={listed}, queued deployment={status}, preview containers={len(containers)}, "
                    f"preview volume present={volume in volumes}, production volume present={prod_volume in volumes}")
            return listed == 404 and status == "cancelled-by-user" and not containers and volume not in volumes and prod_volume in volumes

        try:
            wait(removed, "the deleted preview to stay absent after the queue advances", 45)
        except CheckFailed:
            raise CheckFailed("Preview deletion did not settle. " + last) from None
    _say(capsys, last)
    serves_in_container(bench, production, production_marker)
