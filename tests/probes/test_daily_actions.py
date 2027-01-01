"""Check daily Cancel and Stop actions on a disposable runner."""

import subprocess
import time
from types import SimpleNamespace

import httpx

from ..bench import check, docker, name, wait
from ..deployment import encoded, queue, set_marker
from ..running import host, inspect, proxy
from .test_builds import repository
from .test_compose_apps import COMPOSE, register
from .test_interrupted_more import ACTIVE, _cancel, _container_names, _domain_answer, _running_app_rows
from .test_interrupted_work import _runner, _say
from .test_running_parts import _web
from .test_running_releases import (PR, completed, deploy_release, live_release, prepare, preview,
                                    release_ids, request_release, serves_in_container)
from .test_runtime_settings import _app, _http, _save
from .test_static_sites import _deploy as deploy_replicas
from .test_static_sites import _hosts, _replica_app, _version

GATE = "services:\n" + _web("gate", "dependency", """    healthcheck:
      test: ["CMD", "test", "-f", "/tmp/prrt-release"]
      interval: 1s
      timeout: 2s
      retries: 30
      start_period: 15s
""") + _web("web", "dependent", """    depends_on:
      gate:
        condition: service_healthy
""")


def _compose_rows(uuid, part=None):
    args = ["ps", "-q", "--filter", f"name={uuid}"]
    if part:
        args += ["--filter", f"label=com.docker.compose.service={part}"]
    return [row for cid in docker(*args).splitlines() if (row := inspect(cid)) and row["State"]["Running"]]


def _waiting_gate(uuid):
    if _compose_rows(uuid, "web"):
        return None
    return next((row for row in _compose_rows(uuid, "gate")
                 if row["State"].get("Health", {}).get("Status") == "starting"), None)


def _touch(row, path="/tmp/prrt-release"):
    try:
        docker("exec", row["Id"], "touch", path)
    except subprocess.CalledProcessError:
        current = inspect(row["Id"])
        if current and current["State"]["Running"]:
            raise


def _status(bench, route):
    return str(bench.api("GET", route).get("status") or "").split(":")[0]


def test_PRRT_78(bench, capsys):
    """Keep only the original replicas after cancelling a healthy replacement set."""
    _runner()
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    app = _replica_app(bench, hostname=hostname, rolling_update_drain_seconds=30)
    originals = deploy_replicas(bench, app, count=2)
    _hosts(bench, hostname, originals)
    old_ids = {row["Id"] for row in originals}
    _version(bench, app, "replacement", method="POST")
    job = queue(bench, app)
    endpoint = "deployments/" + job
    bench.step = "Observe two original replicas and two healthy replacement replicas"

    def draining():
        if bench.api("GET", endpoint)["status"] not in ACTIVE:
            return None
        rows = _running_app_rows(app)
        replacements = [row for row in rows if row["Id"] not in old_ids]
        if old_ids <= {row["Id"] for row in rows} and len(replacements) == 2 and all(
                row["State"].get("Health", {}).get("Status") == "healthy" for row in replacements):
            return replacements
        return None

    replacements = wait(draining, "the healthy replacement replica set during drain", 40)
    _cancel(bench, job)
    bench.step = "Check which replicas serve the domain after the drain window"
    time.sleep(33)
    generations = {row["Config"]["Hostname"]: "original" for row in originals}
    generations.update({row["Config"]["Hostname"]: "cancelled" for row in replacements})
    answers = []
    for _ in range(8):
        try:
            reply = httpx.get("http://127.0.0.1/identity", headers={"Host": hostname},
                              timeout=2, trust_env=False)
            answers.append((reply.status_code, generations.get(reply.text.strip(), "other")))
        except httpx.TransportError:
            answers.append(("unavailable", "none"))
    running = {row["Id"] for row in _running_app_rows(app)}
    removed = all(inspect(row["Id"]) is None for row in replacements)
    detail = f"containers={_container_names(app)}, replacement removed={removed}, domain replies={answers}"
    _say(capsys, detail)
    check(running == old_ids and removed and all(answer == (200, "original") for answer in answers),
          "The domain or Docker kept a cancelled replica. " + detail)
    _hosts(bench, hostname, originals)


def test_PRRT_79(bench, capsys):
    """Remove the parts of a cancelled first Docker Compose deployment."""
    _runner()
    with repository(bench, {COMPOSE: GATE}) as url:
        app = register(bench, SimpleNamespace(url=url))
        job = queue(bench, app)
        endpoint = "deployments/" + job
        bench.step = "Find the first Compose deployment waiting on a dependency"

        def waiting():
            if bench.api("GET", endpoint)["status"] in ACTIVE:
                return _waiting_gate(app)
            return None

        gate = wait(waiting, "an active deployment with a waiting Compose dependency", 45)
        _cancel(bench, job)
        _touch(gate)
        bench.step = "Check that neither Compose part runs after cancellation"
        time.sleep(15)
        containers = [row["Name"] for row in _compose_rows(app)]
        saved = bench.api("GET", endpoint)["status"]
        detail = f"deployment={saved}, running containers={containers}"
        _say(capsys, detail)
        check(saved == "cancelled-by-user" and not containers,
              "The cancelled Compose deployment left a part running. " + detail)


def test_PRRT_80(bench, capsys):
    """Keep a stopped application offline while a pending replacement can become healthy."""
    _runner()
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    route, first, old = _app(bench, domains="http://" + hostname, is_force_https_enabled=False,
                             health_check_enabled=True)
    _http(bench, hostname, first)
    app = route.split("/")[1]
    candidate = name()
    set_marker(bench, app, candidate)
    _save(bench, route, health_check_path="/prrt-release", health_check_start_period=20)
    job = queue(bench, app)
    endpoint = "deployments/" + job
    bench.step = "Find the replacement waiting for health while the original runs"

    def starting():
        if bench.api("GET", endpoint)["status"] not in ACTIVE:
            return None
        rows = _running_app_rows(app)
        if not any(row["Id"] == old["Id"] for row in rows):
            return None
        return next((row for row in rows if row["Id"] != old["Id"]
                     and row["State"].get("Health", {}).get("Status") == "starting"), None)

    replacement = wait(starting, "the original and a waiting replacement", 40)
    bench.step = "Stop the application while the replacement waits for health"
    bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
    _touch(replacement)
    time.sleep(30)
    bench.step = "Check the saved state, containers, and application domain"
    saved = _status(bench, route)
    deployment = bench.api("GET", endpoint)["status"]
    running = [row["Name"] for row in _running_app_rows(app)]
    answers = [_domain_answer(hostname, {first: "original", candidate: "replacement"}) for _ in range(3)]
    detail = f"application={saved}, deployment={deployment}, running containers={running}, domain replies={answers}"
    _say(capsys, detail)
    check(saved in {"exited", "stopped"} and deployment not in ACTIVE and not running
          and all(answer[1] in {"other", "none"} for answer in answers),
          "The accepted Stop did not leave the application stopped. " + detail)


def test_PRRT_81(bench, capsys):
    """Stop a service while its first start waits on a Compose dependency."""
    _runner()
    server = host(bench)
    bench.step = "Create and start a service with a waiting dependency"
    route = "services/" + bench.api("POST", "services", 201, {
        "project_uuid": bench.project(), "environment_name": "production", "server_uuid": server,
        "name": name(), "docker_compose_raw": encoded(GATE),
    })["uuid"]
    uuid = route.split("/")[1]
    start = bench.api("POST", route + "/start", 200, {})
    activity = start.get("activity_id")
    check(activity, "The service start returned no activity ID")
    endpoint = f"{route}/activities/{activity}"
    bench.step = "Observe the active start waiting on its first container"

    def waiting():
        if bench.api("GET", endpoint)["status"] in ACTIVE:
            return _waiting_gate(uuid)
        return None

    gate = wait(waiting, "the starting service's waiting dependency", 40)
    bench.step = "Stop the service while Compose waits on its dependency"
    result = bench.http.post(route + "/stop", json={"docker_cleanup": False})
    already_stopped = result.status_code == 400 and "already stopped" in str(result.json().get("message", "")).lower()
    check(result.status_code == 200 or already_stopped, f"Unexpected Stop response HTTP {result.status_code}")
    _touch(gate)
    time.sleep(25)
    bench.step = "Compare the Stop reply and the start activity with the running containers"
    saved = _status(bench, route)
    activity_status = bench.api("GET", endpoint)["status"]
    running = [row["Name"] for row in _compose_rows(uuid)]
    detail = (f"stop HTTP={result.status_code}, already stopped reply={already_stopped}, "
              f"service={saved}, start activity={activity_status}, running containers={running}")
    _say(capsys, detail)
    check(saved in {"exited", "stopped"} and activity_status not in ACTIVE and not running,
          "Stop did not leave the starting service stopped. " + detail)


def test_PRRT_82(bench, capsys):
    """Keep the old preview online after cancelling an active preview redeploy."""
    _runner()
    app, main_marker = prepare(bench)
    route = "applications/" + app
    _save(bench, route, is_preview_deployments_enabled=True)
    main = deploy_release(bench, app)
    marker = name()
    bench.api("PATCH", route + "/envs", 201,
              {"key": "TEST_MARKER", "value": marker, "is_preview": True,
               "is_runtime": True, "is_buildtime": False})
    opened = preview(bench, app, "1")
    completed(bench, opened["deployment_uuid"])
    old = live_release(bench, app, PR)
    serves_in_container(bench, old, marker)
    endpoint = f"{route}/previews/{PR}"
    bench.step = "Read the running status of the original preview"
    wait(lambda: _status(bench, endpoint) == "running", "the original preview's running status", 60)
    before = bench.api("GET", endpoint)
    command = ("touch /tmp/prrt-preview-hook; for i in $(seq 1 40); do "
               "if test -f /tmp/prrt-release; then exit 0; fi; sleep 0.5; done")
    _save(bench, route, pre_deployment_command=command)
    job = request_release(bench, app, pull_request_id=PR)
    deployment_endpoint = "deployments/" + job
    bench.step = "Observe the redeploy hook in the original preview container"

    def in_hook():
        if bench.api("GET", deployment_endpoint)["status"] not in ACTIVE:
            return False
        try:
            docker("exec", old["Id"], "test", "-f", "/tmp/prrt-preview-hook")
            return True
        except subprocess.CalledProcessError:
            return False

    wait(in_hook, "the active preview redeploy hook", 35)
    _cancel(bench, job)
    _touch(old)
    time.sleep(8)
    bench.step = "Compare the preview record, original container, and production container"
    saved = bench.api("GET", endpoint)
    state = bench.api("GET", deployment_endpoint)["status"]
    running = release_ids(app, PR)
    all_previews = release_ids(app, PR, all_states=True)
    detail = (f"preview before={before.get('status')}, after={saved.get('status')}, deployment={state}, "
              f"running previews={len(running)}, total preview containers={len(all_previews)}, "
              f"containers={_container_names(app)}")
    _say(capsys, detail)
    check(saved["uuid"] == before["uuid"] and state == "cancelled-by-user"
          and str(saved.get("status") or "").split(":")[0] == "running"
          and len(running) == len(all_previews) == 1 and old["Id"].startswith(running[0]),
          "The cancelled redeploy did not preserve the original preview. " + detail)
    serves_in_container(bench, old, marker)
    serves_in_container(bench, main, main_marker)
