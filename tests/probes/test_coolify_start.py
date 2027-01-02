"""Restart only Coolify on the disposable runner. Leave Docker and its workloads up.

Source predictions for PHP v4.8.0-rc.2 (app/) and Go origin/laravel-go
(backend/internal/ unless stated otherwise).

80. Keep the data when deleting a service. A retry loses both keep choices.
    The uploads folder can disappear. The named volume can survive because
    the service part and its storage record go before the worker starts.
    PHP Http/Controllers/Api/ServicesController.php:1123-1131, Console/Commands/
    CleanupStuckedResources.php:214-217,458-461, Models/ServiceApplication.php:88-93,
    Jobs/DeleteResourceJob.php:46-53,91-98 and Actions/Service/DeleteService.php:23-31,53-63.
    Go backend/handlers/api/services/delete.go:43-52, cleanup/stuck.go:81,96,111-114,
    jobs/misc/delete_rows.go:80-87 and jobs/misc/delete_resource.go:50-61,379-390,410-417.
81. A queued service restart can replace a running release even though its
    activity says error. Only interrupted imports get a stop request.
    PHP Support/ResourceStartActivity.php:215-234,242-258, Jobs/CoolifyTask.php:63-78,
    Actions/CoolifyTask/RunRemoteProcess.php:155-170. Go databaseops/databaseops.go:228-249,
    activity/run.go:43-57,108-122. The API reports status and exit code together.
82. Do not publish a release after declaring the deployment failed.
    PHP Console/Commands/Init.php:107-114 ends the job. The worker checks
    only cancellations in Jobs/ApplicationDeploymentJob.php:526-532,548-557.
    Go operator/boot.go:311-324 and
    deploy/lifecycle.go:98-100,115-119,263-275 also reject completed jobs.
83. A database start less than two minutes old can get a ten-minute queue
    timeout. Startup clears its reservation while the job remains queued.
    PHP Console/Commands/Init.php:39, Support/DatabaseOperationReservation.php:21-23,43,75-76,
    Support/ResourceStartActivity.php:29, Actions/Database/StartDatabase.php:47-48,160-164.
    Go backend/cmd/coolify/start.go:115-119, operator/framework.go:75-95,
    databaseops/databaseops.go:38,49-55 and dbstart/action.go:51-71,103-114.
84. Keep an application's named volume. Its storage record still exists
    when the new job runs, so the retry can remove the volume itself.
    PHP Http/Controllers/Api/ApplicationsController.php:3802-3810, Console/Commands/
    CleanupStuckedResources.php:95-98, Jobs/DeleteResourceJob.php:46-53,106-107,
    Models/Application.php:552-556,781-793. Go backend/handlers/api/applications/delete.go:26-32,
    cleanup/stuck.go:73,111-114 and jobs/misc/delete_resource.go:50-61,279-282,324-340.

Other checks in the startup code that look correct:
* Already stopped proxies stay off. See Actions/Proxy/CheckProxy.php:43-46
  and proxy/check.go:35-38. The dashboard writes its own files in
  Models/Server.php:1223-1232,1342-1357 and proxy/redirect.go:206-225.
* Existing public addresses stay in place. See bootstrap/helpers/shared.php:3106-3118
  and operator/seed.go:207-225. The settings page explains AUTOUPDATE in
  resources/views/livewire/settings/updates.blade.php:73-75. Go locks the
  control in backend/handlers/web/settings/updates.go:59.
* The server sweep waits a day and keeps containers. See Console/Commands/
  CleanupStuckedResources.php:70-76 and cleanup/stuck.go:179-186.
* Young transfer containers and active transfers are skipped by the rclone
  sweep in Jobs/CleanupHelperContainersJob.php:129-140 and jobs/misc/containers.go:115-132.
  Checking the helper version only advances it in bootstrap/helpers/versions.php:222-228
  and instanceupdate/versions.go:248-257.
"""

from contextlib import contextmanager
from functools import wraps
from ipaddress import IPv4Address
import json
import os
import re
import signal
import subprocess
import time

import httpx

from .. import deployment
from ..bench import CheckFailed, check, docker, name, wait
from ..running import host, inspect, service
from ..workloads import postgres, service_action, service_http
from . import test_running_engines as engines
from . import test_running_releases as releases
from . import test_service_edits as services
from .test_running_backups import _file_exists, _host_output
from .test_service_databases import _sql
from .test_volume_restore import IDLE, _exec_text


class _Deadline(RuntimeError):
    pass


def _bounded(case):
    def expire(*_):
        # Bound worker recovery too if a timeout unwinds the queue context.
        signal.alarm(3)
        raise _Deadline

    @wraps(case)
    def run(bench):
        check(os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted",
              "This case needs a disposable GitHub-hosted runner")
        previous = signal.signal(signal.SIGALRM, expire)
        try:
            signal.alarm(116)
            endpoint = os.getenv("DOCKER_HOST") or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
            check(endpoint == "unix:///var/run/docker.sock", "This case needs the runner's own Docker daemon")
            case(bench)
        except _Deadline:
            raise CheckFailed("The current step was still pending after 116 seconds") from None
        except (subprocess.SubprocessError, httpx.HTTPError):
            raise CheckFailed("The runner command or API request did not complete") from None
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    return run


def _id(value):
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", value), "Unexpected fixture identifier")
    return value


def _online(bench):
    try:
        response = bench.http.get("teams/current", timeout=2)
        return response.status_code == 200 and response.json().get("name") == bench.team
    except (httpx.TransportError, ValueError):
        return False


def _worker(bench, action):
    cli = ("php", "artisan") if bench.php else ("coolify",)
    try:
        docker("exec", "coolify", *cli, "horizon:" + action)
        return True
    except subprocess.CalledProcessError:
        return False


def _restart(bench, observe=None):
    check(signal.getitimer(signal.ITIMER_REAL)[0] > 45, "Too little time left to restart Coolify safely")
    bench.step = "Restart only Coolify and wait for the team API"
    docker("restart", "coolify")
    wait(lambda: _online(bench), "the authenticated API after startup", 35)
    bench.step = "Wait for Coolify to finish startup"

    def ready():
        if observe:
            observe()
        return docker("inspect", "-f", "{{.State.Health.Status}}", "coolify") == "healthy"

    wait(ready, "a healthy Coolify container", 35)


@contextmanager
def _waiting(bench, observe=None):
    # Reproduce a busy worker without depending on the size of its queue.
    # Both versions support the Horizon commands. Never edit the job or its status.
    bench.step = "Let the next request wait in the queue"
    check(signal.getitimer(signal.ITIMER_REAL)[0] > 58, "Too little time left to pause the worker safely")
    try:
        check(_worker(bench, "pause"), "Could not pause the worker")
        time.sleep(4)
        yield
        _restart(bench, observe)
    finally:
        bench.step = "Resume the queue and wait for a running worker"
        wait(lambda: _worker(bench, "continue"), "the worker resume command", 10)
        wait(lambda: _worker(bench, "status"), "a running worker", 25)


# The second copy takes time to shut down. The marker lets
# the test restart Coolify only after the actual delete job reached Docker.
_WRITER = """import signal, sys, time
from pathlib import Path
def finish(*args):
    if Path('/tmp/slow').exists():
        Path('/tmp/stopping').touch()
        time.sleep(24)
    sys.exit(0)
signal.signal(signal.SIGTERM, finish)
Path('/probe/order').write_text('order')
if Path('/upload').is_dir():
    Path('/upload/photo').write_text('photo')
signal.pause()
"""


def _delete(bench, route, cid, interrupt):
    table, uuid = route.split("/")
    check(table in ("services", "applications"), "Unexpected deletion target")
    if interrupt:
        docker("exec", cid, "touch", "/tmp/slow")
    bench.step = "Delete the resource with volume and configuration removal off"
    bench.api("DELETE", route + "?delete_volumes=false&delete_configurations=false&docker_cleanup=false")
    # GET already gives 404 after soft deletion. The job drops the row last.
    row = f"SELECT count(*) FROM {table} WHERE uuid='{_id(uuid)}'"
    if interrupt:
        wait(lambda: _exec_text(cid, "sh", "-c", "test -f /tmp/stopping") == "",
             "the writer to start its graceful shutdown", 15)
        check(_sql(row + " AND deleted_at IS NOT NULL") == "1", "Deletion did not reach the shutdown step")
        _restart(bench)
    bench.step = "Check retained files after the deletion job finishes"
    wait(lambda: _sql(row) == "0", "the deletion job to remove the resource record", 38)
    check(inspect(cid) is None, "The resource record disappeared but its container remained")


def _intact(path, data):
    return _file_exists(path) and _host_output("cat", "--", path) == data


def _keep_data(bench, interrupt):
    compose = f"""services:
  writer:
    image: {IDLE}
    command: {json.dumps(["python", "-c", _WRITER])}
    init: true
    volumes:
      - files:/probe
      - ./uploads:/upload
volumes:
  files:
"""
    route, (writer,) = service(bench, compose, "writer")
    uuid = _id(route.split("/")[1])
    cid = writer["Id"]
    mounts = releases.mounts(writer)
    volume, folder = mounts["/probe"], mounts["/upload"]
    check(volume["Type"] == "volume" and folder["Type"] == "bind"
          and folder["Source"].startswith(f"/data/coolify/services/{uuid}/"),
          "The service did not get its own named volume and uploads folder")
    order, photo = volume["Source"] + "/order", folder["Source"] + "/photo"

    bench.step = "Read the service's order and uploaded file before deletion"
    wait(lambda: _intact(order, b"order") and _intact(photo, b"photo"), "both saved files", 10)
    _delete(bench, route, cid, interrupt)
    return _intact(order, b"order"), _intact(photo, b"photo")


@_bounded
def test_PRSJ_80(bench):
    """Keep the volume and uploads folder when Coolify restarts during service deletion."""
    check(all(_keep_data(bench, False)), "Even an uninterrupted delete removed data selected for retention")
    order, photo = _keep_data(bench, True)
    check(order and photo, "After the interrupted delete with both keep options, "
          f"order in named volume {'present' if order else 'missing'}, "
          f"file in uploads folder {'present' if photo else 'missing'}")


def _web(release):
    program = ("from http.server import HTTPServer, SimpleHTTPRequestHandler\n"
               f"open('index.html', 'w').write('{release}')\n"
               "HTTPServer(('',8080), SimpleHTTPRequestHandler).serve_forever()")
    return f"""services:
  web:
    image: {IDLE}
    init: true
    working_dir: /tmp
    command: {json.dumps(["python", "-c", program])}
"""


@_bounded
def test_PRSJ_81(bench):
    """Match the service restart result to the release that actually answers after an update."""
    route = services._stopped(bench, _web("before"))
    uuid = route.split("/")[1]
    service_action(bench, uuid, "start")
    service_http(uuid, "web", 8080, "/", "before")
    container = "web-" + uuid
    old = inspect(container)["Id"]
    services._edit(bench, route, _web("after"))
    with _waiting(bench):
        activity = bench.api("POST", route + "/restart", 200, {})["activity_id"]
        endpoint = f"{route}/activities/{activity}"
        time.sleep(1.2)
        check(bench.api("GET", endpoint)["status"] == "queued" and inspect(container)["Id"] == old,
              "The service restart did not wait for a worker")

    bench.step = "Compare the service activity, command exit code and served page"

    def outcome():
        row = bench.api("GET", endpoint)
        current = inspect(container)
        if current and current["State"]["Running"] and current["Id"] != old and row.get("finished_at"):
            return row if row.get("exit_code") == 0 else None

    try:
        row = wait(outcome, "the replacement and its final command result", 28)
    except CheckFailed:
        row = bench.api("GET", endpoint)
        current = inspect(container)
        if current and current["Id"] == old and row["status"] in ("error", "cancelled"):
            service_http(uuid, "web", 8080, "/", "before")
            return  # The job really was cancelled and the old release still answers.
        check(current and current["State"]["Running"], "After the queued restart the site is down")
        check(current["Id"] != old, "The restart did not replace the old container")
    service_http(uuid, "web", 8080, "/", "after")

    def result(activity):
        state = activity["status"]
        if state not in ("error", "finished", "queued", "in_progress", "cancelled"):
            state = "other"
        return state + (", exit 0" if activity.get("exit_code") == 0 else ", exit nonzero or missing")

    first = result(row)
    # A second start must leave the page in place and the history accurate.
    _restart(bench)
    wait(lambda: _worker(bench, "status"), "a running worker after the second start", 25)
    bench.step = "Read the page and the same restart activity after a second start"
    service_http(uuid, "web", 8080, "/", "after")
    second = result(bench.api("GET", endpoint))
    check(first == second == "finished, exit 0",
          f"New page live after both starts. Restart activity first {first}, then {second}")


def _served(app, original, changed):
    containers = deployment.containers(app)
    if len(containers) != 1:
        return None
    row = inspect(containers[0])
    if not row:
        return None
    address = row["NetworkSettings"]["Networks"].get("coolify", {}).get("IPAddress")
    if address:
        reply = deployment.response_at(f"http://{IPv4Address(address)}:8080/")
        if reply is not None and reply.status_code == 200:
            return {original: "original", changed: "new"}.get(reply.text, "other")


def test_PRSJ_82(bench, capsys):
    """Keep the original page when Coolify ends a waiting application deployment as failed."""
    @_bounded
    def run(bench):
        signal.alarm(112)
        app, original = releases.prepare(bench, dockerfile=deployment.DOCKERFILE)
        deployment.deploy(bench, app)
        deployment.verify(bench, app, original)
        before = releases.live_release(bench, app)["Id"]
        changed = name()
        deployment.set_marker(bench, app, changed)
        seen = []

        def observe():
            row = bench.api("GET", "deployments/" + job)
            state = row["status"]
            if state not in ("queued", "in_progress", "finished", "failed"):
                state = "other"
            # A worker can take the job between two reads. PHP sets in_progress
            # without clearing the finish time written by startup.
            if state == "in_progress" and row.get("finished_at"):
                state = "in progress with end time"
            if not seen or state != seen[-1]:
                seen.append(state)
            return state

        with _waiting(bench, observe):
            job = deployment.queue(bench, app)
            time.sleep(1.2)
            check(observe() in ("queued", "in_progress") and _served(app, original, changed) == "original",
                  "The new deployment did not wait with the old page online")

        bench.step = "Watch the same deployment after the worker resumes and read the live page"
        started = time.monotonic()

        def settled():
            state = observe()
            # The worker may start the job after startup has marked it failed.
            if state == "finished" or (state == "failed" and time.monotonic() - started >= 18):
                return _served(app, original, changed)

        # Leave time to read each container even when the rollout never settles.
        budget = min(43, max(1, int(signal.getitimer(signal.ITIMER_REAL)[0]) - 12))
        try:
            host_page = wait(settled, "one live page and a final deployment status", budget)
        except CheckFailed:
            observe()
            host_page = _served(app, original, changed)

        bench.step = "Count live application containers and check each page"
        pages = []
        for cid in releases.release_ids(app):
            row = inspect(cid)
            if not row or not row["State"]["Running"] or row["State"]["Restarting"]:
                continue
            # Read each fixture on its own loopback even if its proxy network is gone.
            body = releases.in_container(row, "python", "-c",
                                         "from urllib.request import urlopen\n"
                                         "print(urlopen('http://127.0.0.1:8080/', timeout=2).read().decode())")
            page = {original: "original", changed: "new", None: "no HTTP reply"}.get(body, "other")
            pages.append(("old" if row["Id"] == before else "replacement", page))
        detail = f"running={len(pages)}, " + (", ".join(f"{part} serves {page}" for part, page in sorted(pages))
                                              or "no live page")
        detail += f", host check {host_page or 'no single reply'}, deployment {' then '.join(seen)}"
        with capsys.disabled():
            print("PRSJ-82 " + detail, flush=True)
        ended = "failed" in seen or "in progress with end time" in seen
        expected = "original" if ended else "new"
        check(len(pages) == 1 and pages[0][1] == host_page == expected
              and seen[-1] == ("failed" if ended else "finished"), detail)

    run(bench)


def _database_result(uuid):
    # The start API returns no activity ID. Read only the state and a fixed
    # category for the message displayed in the database start log.
    return _sql(f"""SELECT CASE
        WHEN properties->>'error' LIKE 'The queued start or restart waited too long%' THEN 'expired'
        WHEN properties->>'status' IN ('finished','error','failed','queued','in_progress')
             THEN properties->>'status' ELSE 'other' END
        FROM activity_log WHERE properties->>'type_uuid'='{_id(uuid)}'
        AND properties->>'operation'='database-start' ORDER BY id DESC LIMIT 1""")


def _postgres_ready(container):
    try:
        return postgres(container, "SELECT 1") == "1"
    except subprocess.CalledProcessError:
        return False


@_bounded
def test_PRSJ_83(bench):
    """Keep a fresh PostgreSQL start request through a short Coolify update."""
    route, uuid = engines._create(bench, "postgresql", instant_deploy=False)
    with _waiting(bench):
        requested = time.monotonic()
        bench.api("POST", route + "/start", 200, {})
        time.sleep(1.2)
        check(not _database_result(uuid) and inspect(uuid) is None,
              "The database start did not wait for a worker")

    bench.step = "Read the database start result after Coolify comes back"

    def terminal():
        result = _database_result(uuid)
        return result if result in ("expired", "finished", "failed", "error") else None

    try:
        result = wait(terminal, "a final database start activity", 32)
    except CheckFailed:
        result = _database_result(uuid) or "no activity"
    age = int(time.monotonic() - requested)
    if result == "finished":
        wait(lambda: _postgres_ready(uuid), "PostgreSQL to answer the original request", 15)
        return
    check(inspect(uuid) is None, f"Start log says {result} but PostgreSQL has a container")
    check(result in ("expired", "error", "failed"),
          f"PostgreSQL is still down after {age}s, start log shows {result}")
    bench.step = "Repeat the same start without changing the database"
    bench.api("POST", route + "/start", 200, {})
    wait(lambda: _postgres_ready(uuid), "the same database to answer after a manual retry", 30)
    reason = "queue timeout" if result == "expired" else result
    raise CheckFailed(f"PostgreSQL stayed down, start log showed {reason} within {age}s, "
                      "the same request after startup worked")


def _keep_orders(bench, interrupt):
    host(bench)
    command = json.dumps(["python", "-c", _WRITER])
    dockerfile = f"FROM {IDLE}\nEXPOSE 8080\nCMD {command}\n"
    _, app, _, _ = deployment.create(bench, dockerfile=dockerfile)
    route = "applications/" + app
    releases.save(bench, app, health_check_enabled=False, stop_grace_period=30)
    bench.api("POST", route + "/storages", 201, dict(type="persistent", name="orders", mount_path="/probe"))
    writer = releases.deploy_release(bench, app)
    volume = releases.mounts(writer).get("/probe", {})
    check(volume.get("Type") == "volume", "The application has no orders volume")
    order = volume["Source"] + "/order"
    bench.step = "Read the order from the application's named volume"
    wait(lambda: _intact(order, b"order"), "a saved order", 10)
    _delete(bench, route, writer["Id"], interrupt)
    present = volume["Name"] in docker("volume", "ls", "-q").splitlines()
    return present, _intact(order, b"order")


@_bounded
def test_PRSJ_84(bench):
    """Keep the orders volume when Coolify restarts during application deletion."""
    check(all(_keep_orders(bench, False)), "Even an uninterrupted delete removed the retained orders")
    volume, order = _keep_orders(bench, True)
    check(volume, "The interrupted delete removed the application's volume with volume deletion off")
    check(order, "The volume remains but the saved order is missing after interrupted deletion")
