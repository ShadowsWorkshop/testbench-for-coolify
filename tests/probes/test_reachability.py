"""Sample the real proxy while Coolify replaces running applications."""

import json
import threading
from collections import Counter
from time import monotonic

import httpx

from ..bench import CheckFailed, check, name, wait
from ..deployment import create, queue
from ..running import host, inspect
from .test_compose_apps import COMPOSE, Repository, git_http, register
from .test_running_variables import environment, save
from .test_static_sites import _rows

IMAGE = "python:3.12.11-alpine3.22"
ACTIVE = ("queued", "pending", "in_progress")
SERVER = """import os, signal, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = os.environ["TEST_MARKER"].encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

def stop(*args):
    time.sleep(int(os.environ.get("STOP_DELAY", "0")))
    raise SystemExit(0)

signal.signal(signal.SIGTERM, stop)
time.sleep(int(os.environ.get("START_DELAY", "0")))
ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("APP_PORT", "8080"))), Handler).serve_forever()
"""
DOCKERFILE = f"FROM {IMAGE}\nEXPOSE 8080 8081\nCMD " + json.dumps(["python", "-c", SERVER])


def _remaining(deadline, limit):
    return max(0, min(deadline - monotonic(), limit))


def _proxy(bench, kind, deadline):
    route = "servers/" + host(bench) + "/proxy"
    bench.step = "Start the selected proxy on the fixture server"
    saved = (bench.api("GET", route).get("proxy_type") or "").upper()

    def running():
        row = inspect("coolify-proxy")
        return row and row["State"]["Running"] and kind.lower() in row["Config"]["Image"].lower()

    if saved != kind:
        bench.api("PATCH", route, 200, {"proxy_type": kind})
    elif not running():
        bench.api("POST", route + "/restart", 200, {})
    wait(running, "the selected fixture proxy", _remaining(deadline, 25))


def _request(client, hostname, old, new):
    try:
        reply = client.get("http://127.0.0.1/", headers={"Host": hostname})
    except httpx.TransportError:
        return "error"
    if reply.status_code != 200:
        return "error"
    if reply.text == old:
        return "old"
    if reply.text == new:
        return "new"
    return "wrong"


def _record(hostname, old, new, halt, counts):
    with httpx.Client(timeout=0.19, trust_env=False) as client:
        while not halt.is_set():
            started = monotonic()
            counts[_request(client, hostname, old, new)] += 1
            halt.wait(max(0, 0.2 - (monotonic() - started)))


def _counts(counts):
    return (f"Old {counts['old']}, new {counts['new']}, "
            f"errors {counts['error']}, wrong body {counts['wrong']}.")


def _deployment(bench, uuid, deadline):
    def terminal():
        status = bench.api("GET", "deployments/" + uuid)["status"]
        return status if status not in ACTIVE else None

    return wait(terminal, "a completed deployment", _remaining(deadline, 44))


def _initial(bench, app, hostname, old, deadline):
    bench.step = "Deploy the baseline and wait for its proxy route"
    check(_deployment(bench, queue(bench, app), deadline) == "finished", "The baseline deployment failed")
    with httpx.Client(timeout=0.19, trust_env=False) as client:
        wait(lambda: _request(client, hostname, old, None) == "old", "the baseline proxy response",
             _remaining(deadline, 16))


def _observe(bench, app, hostname, old, new, deadline, *, change, settle=3, verify=None):
    control, halt = Counter(), threading.Event()
    thread = threading.Thread(target=_record, args=(hostname, old, new, halt, control), daemon=True)
    bench.step = "Check traffic without a deployment"
    thread.start()
    halt.wait(min(1.7, _remaining(deadline, 1.7)))
    halt.set()
    thread.join(0.5)
    check(control["old"] >= 6 and sum(control.values()) == control["old"],
          "Traffic was unstable before any change. " + _counts(control))

    observed, halt = Counter(), threading.Event()
    thread = threading.Thread(target=_record, args=(hostname, old, new, halt, observed), daemon=True)
    bench.step = "Measure proxy traffic through deployment and after it finishes"
    thread.start()
    try:
        change()
        status = _deployment(bench, queue(bench, app), deadline)
        halt.wait(_remaining(deadline, settle))
    except CheckFailed as error:
        halt.set()
        thread.join(0.5)
        raise CheckFailed(f"{error}. {_counts(observed)}") from None
    finally:
        halt.set()
        thread.join(0.5)

    summary = _counts(observed)
    check(status == "finished", "The changed application did not deploy. " + summary)
    check(observed["error"] == 0 and observed["wrong"] == 0,
          "Visitors got errors or the wrong response during a deployment marked finished. " + summary)
    if new is not None:
        with httpx.Client(timeout=0.19, trust_env=False) as client:
            check(observed["new"] > 0 and _request(client, hostname, old, new) == "new",
                  "The deployment finished but the proxy did not settle on the new version. " + summary)
    if verify is not None:
        check(verify(), "The deployment finished but the changed worker did not run. " + summary)


def _app_fixture(bench, hostname, *, healthy, stop_delay=0):
    _, app, _, old = create(bench, dockerfile=DOCKERFILE)
    route = "applications/" + app
    bench.api("PATCH", route, 200, {
        "domains": f"http://{hostname}", "ports_exposes": "8080", "is_force_https_enabled": False,
        "health_check_enabled": healthy, "health_check_host": "127.0.0.1",
        "health_check_interval": 1, "health_check_timeout": 2, "health_check_retries": 4,
        "health_check_start_period": 0, "stop_grace_period": 12,
    })
    if stop_delay:
        save(bench, route, "STOP_DELAY", str(stop_delay))
    return app, route, old


def test_PRPF_79(bench):
    """Keep serving the old version while a new version without a health check warms up."""
    # Go: backend/internal/deploy/rolling_health.go:51-55 marks no-healthcheck containers ready.
    # PHP: app/Jobs/ApplicationDeploymentJob.php:4228-4232 does the same; bootstrap/helpers/constants.php:70 gives 5 s.
    deadline = monotonic() + 97
    _proxy(bench, "TRAEFIK", deadline)
    hostname = name() + ".example.test"
    app, route, old = _app_fixture(bench, hostname, healthy=False)
    _initial(bench, app, hostname, old, deadline)
    new = name()

    def change():
        save(bench, route, "TEST_MARKER", new, method="PATCH")
        save(bench, route, "START_DELAY", "13")

    _observe(bench, app, hostname, old, new, deadline, change=change, settle=15)


def _port_change(bench, kind):
    deadline = monotonic() + 97
    _proxy(bench, kind, deadline)
    hostname = name() + ".example.test"
    app, route, old = _app_fixture(bench, hostname, healthy=True, stop_delay=4)
    _initial(bench, app, hostname, old, deadline)
    new = name()

    def change():
        save(bench, route, "TEST_MARKER", new, method="PATCH")
        save(bench, route, "APP_PORT", "8081")
        bench.step = "Change the internal port and its health check without changing the domain"
        bench.api("PATCH", route, 200, {"ports_exposes": "8081", "health_check_port": "8081"})

    _observe(bench, app, hostname, old, new, deadline, change=change, settle=7)


def test_PRPF_80(bench):
    """Keep the Traefik domain reachable while the internal port changes."""
    # Go: backend/internal/compose/labels.go:188-195, backend/internal/deploy/rolling.go:154-162.
    # PHP: bootstrap/helpers/docker.php:1339, app/Jobs/ApplicationDeploymentJob.php:4163-4174.
    _port_change(bench, "TRAEFIK")


def test_PRPF_81(bench):
    """Keep the Caddy domain reachable while the internal port changes."""
    # Go: backend/internal/compose/labels.go:290-295, backend/internal/deploy/rolling.go:154-162.
    # PHP: bootstrap/helpers/docker.php:1003, app/Jobs/ApplicationDeploymentJob.php:4163-4174.
    _port_change(bench, "CADDY")


def test_PRPF_82(bench, git_http, tmp_path):
    """Keep the unchanged web service reachable when a Compose worker changes."""
    # Go: backend/internal/deploy/compose.go:111-124 stops the old project before starting services.
    # PHP: app/Jobs/ApplicationDeploymentJob.php:1066-1069 does the same.
    deadline = monotonic() + 97
    _proxy(bench, "TRAEFIK", deadline)
    hostname, old = name() + ".example.test", name()
    repo = Repository(git_http, tmp_path / "checkout")
    command = json.dumps(["python", "-c", SERVER])

    def publish(worker):
        repo.publish({COMPOSE: f"""services:
  web:
    image: {IMAGE}
    command: {command}
    environment:
      TEST_MARKER: {old}
      START_DELAY: "4"
  worker:
    image: {IMAGE}
    command: {command}
    environment:
      TEST_MARKER: {worker}
"""})

    publish("worker-first")
    app = register(bench, repo, docker_compose_domains=[
        {"name": "web", "domain": f"http://{hostname}:8080"},
    ])
    _initial(bench, app, hostname, old, deadline)
    check(any(environment(row).get("TEST_MARKER") == "worker-first" for row in _rows(app)),
          "The baseline worker did not run")
    _observe(bench, app, hostname, old, None, deadline, change=lambda: publish("worker-second"), verify=lambda: any(
        environment(row).get("TEST_MARKER") == "worker-second" for row in _rows(app)
    ))
