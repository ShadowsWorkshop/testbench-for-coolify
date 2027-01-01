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


GRACEFUL_SERVER = SERVER.split("\ndef stop(", 1)[0] + """
import threading

def close_after_delay():
    time.sleep(int(os.environ.get("STOP_DELAY", "0")))
    server.shutdown()

def stop(*args):
    threading.Thread(target=close_after_delay, daemon=True).start()

with ThreadingHTTPServer(("0.0.0.0", int(os.environ.get("APP_PORT", "8080"))), Handler) as server:
    signal.signal(signal.SIGTERM, stop)
    server.serve_forever()
"""
GRACEFUL_DOCKERFILE = f"FROM {IMAGE}\nEXPOSE 8080 8081\nCMD " + json.dumps(["python", "-c", GRACEFUL_SERVER])


def _timed_request(client, hostname, old, new, origin):
    elapsed = monotonic() - origin
    try:
        reply = client.get("http://127.0.0.1/", headers={"Host": hostname})
    except httpx.TimeoutException:
        return "error", elapsed, "timeout"
    except httpx.ConnectError:
        return "error", elapsed, "no connection"
    except httpx.TransportError:
        return "error", elapsed, "connection lost"
    if reply.status_code != 200:
        return "error", elapsed, f"HTTP {reply.status_code}"
    if reply.text == old:
        return "old", elapsed, None
    if reply.text == new:
        return "new", elapsed, None
    return "wrong", elapsed, "wrong body"


def _sample_handoff(hostname, old, new, origin, halt, samples):
    from concurrent.futures import ThreadPoolExecutor

    # Keep sending at 200 ms even while an earlier request is waiting for its one-second timeout.
    with httpx.Client(timeout=1.0, trust_env=False) as client, ThreadPoolExecutor(max_workers=6) as pool:
        requests = []
        while not halt.is_set():
            requests.append(pool.submit(_timed_request, client, hostname, old, new, origin))
            halt.wait(0.2)
        samples.extend(future.result() for future in requests)


def _handoff_summary(samples, origin_label):
    counts = Counter(outcome for outcome, _, _ in samples)
    failures = sorted((elapsed, reason) for _, elapsed, reason in samples if reason is not None)
    details = _counts(counts)
    if failures:
        first, last = failures[0], failures[-1]
        reasons = Counter(reason for _, reason in failures)
        breakdown = ", ".join(f"{reason} {count}" for reason, count in sorted(reasons.items()))
        details += (f" First error +{first[0]:.2f}s ({first[1]}), last error +{last[0]:.2f}s ({last[1]}) "
                    f"from {origin_label}. Reasons: {breakdown}.")
    return details


def _graceful_fixture(bench, hostname):
    _, app, _, old = create(bench, dockerfile=GRACEFUL_DOCKERFILE)
    route = "applications/" + app
    bench.api("PATCH", route, 200, {
        "domains": f"http://{hostname}", "ports_exposes": "8080", "is_force_https_enabled": False,
        "health_check_enabled": True, "health_check_host": "127.0.0.1",
        "health_check_interval": 1, "health_check_timeout": 2, "health_check_retries": 4,
        "health_check_start_period": 0, "stop_grace_period": 12,
    })
    save(bench, route, "STOP_DELAY", "4")
    return app, route, old


def _compare_handoff(bench, kind, *, graceful, change_port):
    deadline = monotonic() + 96
    _proxy(bench, kind, deadline)
    hostname = name() + ".example.test"
    if graceful:
        app, route, old = _graceful_fixture(bench, hostname)
    else:
        app, route, old = _app_fixture(bench, hostname, healthy=True, stop_delay=4)
    new = name()

    bench.step = "Deploy the unchanged baseline and wait for its proxy route"
    check(_deployment(bench, queue(bench, app), deadline) == "finished", "The baseline deployment failed")
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        wait(lambda: _timed_request(client, hostname, old, new, monotonic())[0] == "old",
             "the baseline proxy response", _remaining(deadline, 16))

    bench.step = "Check traffic without a change"
    control, halt = [], threading.Event()
    thread = threading.Thread(target=_sample_handoff,
                              args=(hostname, old, new, monotonic(), halt, control), daemon=True)
    thread.start()
    halt.wait(_remaining(deadline, 1.8))
    halt.set()
    thread.join(1.3)
    check(len(control) >= 6 and all(outcome == "old" for outcome, _, _ in control),
          "Traffic was unstable before any change. " + _handoff_summary(control, "the baseline"))

    save(bench, route, "TEST_MARKER", new, method="PATCH")
    if change_port:
        save(bench, route, "APP_PORT", "8081")
        bench.step = "Change the internal port and its health check"
        bench.api("PATCH", route, 200, {"ports_exposes": "8081", "health_check_port": "8081"})

    bench.step = "Measure proxy traffic during the handoff"
    samples, halt = [], threading.Event()
    origin = monotonic()
    thread = threading.Thread(target=_sample_handoff,
                              args=(hostname, old, new, origin, halt, samples), daemon=True)
    deployment_error = None
    status = None
    thread.start()
    try:
        status = _deployment(bench, queue(bench, app), deadline)
        halt.wait(_remaining(deadline, 7))
    except CheckFailed as error:
        deployment_error = str(error)
    finally:
        halt.set()
        thread.join(1.3)

    summary = _handoff_summary(samples, "deployment start")
    check(deployment_error is None, f"{deployment_error} {summary}")
    check(status == "finished", "The deployment did not finish. " + summary)
    check(all(reason is None for _, _, reason in samples), "Visitors saw a handoff error. " + summary)
    check(samples and samples[-1][0] == "new", "The proxy did not settle on the new version. " + summary)


def test_PRPF_83(bench):
    """Measure a Traefik redeploy with the same port and a blocking stop handler."""
    _compare_handoff(bench, "TRAEFIK", graceful=False, change_port=False)


def test_PRPF_84(bench):
    """Measure a Caddy redeploy with the same port and a blocking stop handler."""
    _compare_handoff(bench, "CADDY", graceful=False, change_port=False)


def test_PRPF_85(bench):
    """Keep Traefik traffic working across a port change with graceful shutdown."""
    _compare_handoff(bench, "TRAEFIK", graceful=True, change_port=True)


def test_PRPF_86(bench):
    """Keep Caddy traffic working across a port change with graceful shutdown."""
    _compare_handoff(bench, "CADDY", graceful=True, change_port=True)


def test_PRPF_87(bench):
    """Keep Traefik traffic working across a same-port redeploy with graceful shutdown."""
    _compare_handoff(bench, "TRAEFIK", graceful=True, change_port=False)


CLOSING_SERVER = """import os, signal, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

slow_started = threading.Event()
listener_closed = threading.Event()
closed_at = None

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = os.environ["TEST_MARKER"]
        if self.path == "/slow-ready":
            body = "ready" if slow_started.is_set() else "waiting"
        elif self.path == "/slow":
            slow_started.set()
            if not listener_closed.wait(45):
                self.send_error(504)
                return
            time.sleep(4)
            body += "-complete"
        data = body.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        if self.path == "/slow":
            self.send_header("X-Fixture-Listener-Closed", str(closed_at))
        self.end_headers()
        self.wfile.write(data)

class Server(ThreadingHTTPServer):
    daemon_threads = False

def stop(*args):
    threading.Thread(target=server.shutdown, daemon=True).start()

server = Server(("0.0.0.0", 8080), Handler)
signal.signal(signal.SIGTERM, stop)
try:
    server.serve_forever(poll_interval=0.05)
finally:
    server.socket.close()
    closed_at = time.time()
    listener_closed.set()
    server.server_close()
"""
CLOSING_DOCKERFILE = f"FROM {IMAGE}\nEXPOSE 8080\nCMD " + json.dumps(["python", "-c", CLOSING_SERVER])


def _hold_slow_request(hostname, old, result, timeout):
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            response = client.get("http://127.0.0.1/slow", headers={"Host": hostname})
        if response.status_code != 200:
            result.append((f"HTTP {response.status_code}", None))
        elif response.text != old + "-complete":
            result.append(("wrong or incomplete body", None))
        else:
            result.append(("complete", float(response.headers["X-Fixture-Listener-Closed"])))
    except httpx.TimeoutException:
        result.append(("timeout", None))
    except httpx.ConnectError:
        result.append(("no connection", None))
    except httpx.TransportError:
        result.append(("connection lost", None))
    except (KeyError, ValueError):
        result.append(("missing listener-close time", None))


def _wait_for_slow_request(hostname, deadline):
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        def accepted():
            try:
                reply = client.get("http://127.0.0.1/slow-ready", headers={"Host": hostname})
            except httpx.TransportError:
                return False
            return reply.status_code == 200 and reply.text == "ready"

        wait(accepted, "the slow request to enter the old container", _remaining(deadline, 7))


def _compare_closed_listener(bench, kind, *, slow):
    from time import time

    deadline = monotonic() + 96
    _proxy(bench, kind, deadline)
    hostname = name() + ".example.test"
    _, app, _, old = create(bench, dockerfile=CLOSING_DOCKERFILE)
    route = "applications/" + app
    bench.api("PATCH", route, 200, {
        "domains": f"http://{hostname}", "ports_exposes": "8080", "is_force_https_enabled": False,
        "health_check_enabled": True, "health_check_host": "127.0.0.1",
        "health_check_interval": 1, "health_check_timeout": 2, "health_check_retries": 4,
        "health_check_start_period": 0, "stop_grace_period": 12,
    })
    new = name()
    bench.step = "Deploy the unchanged baseline and wait for its proxy route"
    check(_deployment(bench, queue(bench, app), deadline) == "finished", "The baseline deployment failed")
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        wait(lambda: _timed_request(client, hostname, old, new, monotonic())[0] == "old",
             "the baseline proxy response", _remaining(deadline, 16))

    bench.step = "Check traffic without a change"
    control, halt = [], threading.Event()
    sampler = threading.Thread(target=_sample_handoff,
                               args=(hostname, old, new, monotonic(), halt, control), daemon=True)
    sampler.start()
    halt.wait(_remaining(deadline, 1.8))
    halt.set()
    sampler.join(1.3)
    check(len(control) >= 6 and all(outcome == "old" for outcome, _, _ in control),
          "Traffic was unstable before any change. " + _handoff_summary(control, "the baseline"))

    save(bench, route, "TEST_MARKER", new, method="PATCH")
    slow_result = []
    if slow:
        bench.step = "Confirm an in-flight request in the old container"
        slow_request = threading.Thread(
            target=_hold_slow_request,
            args=(hostname, old, slow_result, max(1, _remaining(deadline, 52))),
            daemon=True,
        )
        slow_request.start()
        _wait_for_slow_request(hostname, deadline)

    bench.step = "Measure fast requests while the old listener shuts down"
    samples, halt = [], threading.Event()
    origin, wall_origin = monotonic(), time()
    sampler = threading.Thread(target=_sample_handoff,
                               args=(hostname, old, new, origin, halt, samples), daemon=True)
    status, deployment_error = None, None
    sampler.start()
    try:
        status = _deployment(bench, queue(bench, app), deadline)
        halt.wait(_remaining(deadline, 6))
    except CheckFailed as error:
        deployment_error = str(error)
    finally:
        halt.set()
        sampler.join(1.3)
    summary = _handoff_summary(samples, "deployment start")

    if slow:
        slow_request.join(_remaining(deadline, 2))
        result, listener_at = slow_result[0] if slow_result else ("no complete reply", None)
        summary += f" In-flight request: {result}."
        if listener_at is not None:
            closed = listener_at - wall_origin
            during = sum(reason is not None and closed <= elapsed <= closed + 4
                         for _, elapsed, reason in samples)
            summary += f" Listener closed at +{closed:.2f}s. Fast errors during the four-second drain: {during}."
    check(deployment_error is None, f"{deployment_error} {summary}")
    check(status == "finished", "The deployment did not finish. " + summary)
    if slow:
        check(result == "complete", "The in-flight request did not get its complete old-version reply. " + summary)
    errors = sum(outcome == "error" for outcome, _, _ in samples)
    check(errors <= (0 if slow else 1) and not any(outcome == "wrong" for outcome, _, _ in samples),
          "Fast requests failed during the handoff. " + summary)
    check(samples and samples[-1][0] == "new", "The proxy did not settle on the new version. " + summary)


def test_PRPF_88(bench):
    """Keep Traefik requests working while a closed listener drains an active request."""
    _compare_closed_listener(bench, "TRAEFIK", slow=True)


def test_PRPF_89(bench):
    """Keep Caddy requests working while a closed listener drains an active request."""
    _compare_closed_listener(bench, "CADDY", slow=True)


def test_PRPF_90(bench):
    """Keep Traefik requests working when the old listener closes with nothing to drain."""
    _compare_closed_listener(bench, "TRAEFIK", slow=False)
