"""Check that a retired webhook endpoint cannot disable its replacement."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from time import monotonic, sleep

from ..bench import check, name, wait
from ..deployment import queue
from ..running import host
from .test_image_reports import quoted, sql


CHANNEL = "notifications/webhook"
HOST = "host.docker.internal"
EVENT_FLAG = "scheduled_task_success_webhook_notifications"


@contextmanager
def _allow_receiver():
    column = "webhook_allowed_internal_hosts"
    saved = sql(f"SELECT COALESCE(CAST({column} AS TEXT),'') FROM instance_settings WHERE id=0")
    hosts = json.loads(saved or "null") or []
    if HOST in hosts:
        yield
        return
    sql(f"UPDATE instance_settings SET {column}={quoted(json.dumps([*hosts, HOST]))} WHERE id=0")
    try:
        yield
    finally:
        restored = quoted(saved) if saved else "NULL"
        sql(f"UPDATE instance_settings SET {column}={restored} WHERE id=0")


@contextmanager
def _receiver():
    retired = Event()
    lock = Lock()
    received = set()
    old, new = "/" + name(), "/" + name()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            status = 200
            if self.path == old:
                status = 404 if retired.is_set() else 503
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            try:
                payload = json.loads(body)
            except ValueError:
                payload = {}
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            if isinstance(payload, dict) and payload.get("event") == "task_success":
                with lock:
                    received.add((self.path, status, payload.get("task_uuid")))

        def log_message(self, *_):
            pass

    def delivered(path, status, tasks):
        with lock:
            return sum((path, status, task) in received for task in tasks)

    with ThreadingHTTPServer(("0.0.0.0", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://{HOST}:{server.server_port}", old, new, retired, delivered
        finally:
            server.shutdown()
            thread.join()


def _application(bench):
    server = host(bench)
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    app = bench.api("POST", "applications/dockerimage", 201, {
        "name": name(), "project_uuid": project, "environment_uuid": env, "server_uuid": server,
        "docker_registry_image_name": "nginx", "docker_registry_image_tag": "1.29.4-alpine",
        "ports_exposes": "80", "autogenerate_domain": False, "health_check_enabled": False,
    })["uuid"]
    deployment = queue(bench, app)
    bench.step = "Wait for the application used by the scheduled tasks"

    def ready():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        check(status not in ("failed", "cancelled-by-user"), "Actual: the fixture deployment did not finish")
        return status == "finished"

    wait(ready, "a running application for the scheduled tasks", 40)
    return f"applications/{app}/scheduled-tasks"


def _run(bench, route, task):
    bench.api("POST", f"{route}/{task}/execute", 200, {})


def test_PRPH_08(bench):
    """Keep the replacement webhook enabled when deliveries to the retired endpoint fail."""
    route = _application(bench)
    bench.step = "Create the control, retry, and follow-up tasks"
    tasks = [bench.api("POST", route, 201, {"name": name(), "command": "true", "frequency": "@yearly"})["uuid"]
             for _ in range(5)]
    control, *pending, follow_up = tasks
    with _allow_receiver(), _receiver() as (base, old, new, retired, delivered):
        original = bench.api("GET", CHANNEL)
        fields = ("webhook_enabled", "webhook_url", "webhook_authorization_header", EVENT_FLAG)
        restore = {field: original[field] for field in fields if field in original}
        try:
            bench.step = "Verify that the replacement receiver can receive a task success message"
            bench.api("PATCH", CHANNEL, 200, {"webhook_enabled": True, "webhook_url": base + new,
                                             "webhook_authorization_header": "", EVENT_FLAG: True})
            _run(bench, route, control)
            wait(lambda: delivered(new, 200, [control]), "a control message accepted by the replacement", 15)

            bench.step = "Queue three deliveries while the old receiver returns HTTP 503"
            bench.api("PATCH", CHANNEL, 200, {"webhook_url": base + old})
            for task in pending:
                _run(bench, route, task)
            wait(lambda: delivered(old, 503, pending) == len(pending), "three distinct deliveries queued for retry", 18)

            bench.step = "Save the working replacement and retire the old receiver"
            bench.api("PATCH", CHANNEL, 200, {"webhook_url": base + new})
            check(bench.api("GET", CHANNEL).get("webhook_enabled") is True,
                  "Actual: the replacement was already disabled before the old receiver returned HTTP 404")
            retired.set()
            deadline = monotonic() + 15
            while delivered(old, 404, pending) < len(pending) and monotonic() < deadline:
                sleep(0.25)

            bench.step = "Check that the next event still reaches the replacement receiver"
            _run(bench, route, follow_up)
            deadline = monotonic() + 12
            while monotonic() < deadline and bench.api("GET", CHANNEL).get("webhook_enabled") is True:
                if delivered(new, 200, [follow_up]):
                    break
                sleep(0.5)
            settings = bench.api("GET", CHANNEL)
            count = delivered(old, 404, pending)
            actual = "replacement was disabled" if not settings.get("webhook_enabled") else (
                "replacement accepted the next message" if delivered(new, 200, [follow_up]) else
                "replacement stayed enabled but received no next message")
            check(actual == "replacement accepted the next message",
                  f"Expected the working replacement to receive the next message. Actual: {actual}. "
                  f"Retired receiver returned HTTP 404 for {count} pending events.")
        finally:
            bench.api("PATCH", CHANNEL, 200, restore or {"webhook_enabled": False})
