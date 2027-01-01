"""Observe Docker, the HTTP applications and the data behind the API."""
import ipaddress
import json
import time

import httpx

from migration.seed import DATABASES, VOLUME
from tests.bench import check, docker, name, wait
from tests.deployment import queue, response_at
from tests.probes import test_running_backups as backups
from tests.probes.test_running_apps import file_bytes
from tests.probes.test_schedules import _history
from tests.probes.test_variables_scope import _expect, _terminal
from tests.running import IMAGE, inspect
from tests.workloads import postgres, service_action


def registry():
    check(docker("image", "inspect", "--format", "{{.Id}}", IMAGE), "Local fixture missing")
    repository, tag = IMAGE.split("/", 1)[1].rsplit(":", 1)
    reply = response_at(f"http://127.0.0.1:5000/v2/{repository}/tags/list")
    check(reply is not None and reply.status_code == 200 and tag in reply.json()["tags"], "Registry tag missing")


def containers(data):
    ids = docker("ps", "-q").splitlines()
    try:
        rows = json.loads(docker("inspect", *ids))
    except Exception:
        # A short-lived helper may have ended between ps and inspect.
        rows = [row for ident in ids if (row := inspect(ident))]
    found = {}
    for row in rows:
        key = row["Name"].lstrip("/")
        if key == "coolify":
            continue
        label = next((kind for kind, route in data.routes.items() if route.split("/")[1] in key), key)
        found.setdefault(label, []).append(row)
    return found


def state(data):
    result = {}
    for label, rows in containers(data).items():
        # Never expose a Docker name as a report label.
        if label not in data.routes and label not in ("coolify-db", "coolify-redis", "coolify-proxy", "coolify-sentinel"):
            label = "other"
        for row in rows:
            status = row["State"]
            result.setdefault("Docker " + label, []).append(dict(
                id=row["Id"], started_at=status["StartedAt"], status=status["Status"],
                health=status.get("Health", {}).get("Status"), restarts=row["RestartCount"],
                image=row["Image"], mounts=row["Mounts"], environment=row["Config"]["Env"]))
    return {label: rows[0] if len(rows) == 1 else rows for label, rows in result.items()}


def web_container(data, label):
    uuid = data.routes[label].split("/")[1]
    ids = docker("ps", "-q", "--filter", "name=" + uuid).splitlines()
    if len(ids) == 1:
        return inspect(ids[0])


def answer(row, label):
    network = next(net for net in row["NetworkSettings"]["Networks"].values() if net["IPAddress"])
    host = ipaddress.IPv4Address(network["IPAddress"])
    reply = response_at(f"http://{host}:{80 if label == 'template' else 8080}/")
    if reply is not None:
        return reply.status_code, reply.content


def http_state(data):
    replies = {}
    for label in data.routes:
        if label in DATABASES:
            continue
        row = web_container(data, label)
        result = answer(row, label) if row else None
        replies["HTTP " + label] = dict(status=result[0], content=result[1]) if result else None
    for prefix in ("", "www."):
        try:
            reply = httpx.get("http://127.0.0.1/docs/", headers={"Host": prefix + data.domain},
                              timeout=3, trust_env=False)
            value = dict(status=reply.status_code, content=reply.content, redirect=reply.headers.get("location"))
        except httpx.TransportError:
            value = None
        replies["HTTP " + prefix + "domain"] = value
    return replies


def verify_web(bench, data, label, previous=None):
    def ready():
        row = web_container(data, label)
        if not row or row["State"]["StartedAt"] == previous:
            return
        result = answer(row, label)
        if result and result[0] == 200:
            return row, result[1]

    row, body = wait(ready, "a fresh process with HTTP 200", 35)
    if label != "template":
        check(body == data.markers[label].encode(), "HTTP marker changed")
    if label == "image":
        _expect(bench, row, LOCKED=data.secret, FROM_TEAM="shared", FROM_PROJECT="shared",
                FROM_ENVIRONMENT="shared", FROM_SERVER="shared", PREVIEW_VALUE="live")
        check(file_bytes(row, "/bench/setting.txt") == data.file, "File content changed")
    return row


def deploy(bench, uuid):
    result, = bench.api("POST", "deploy", 200, {"uuid": uuid, "force": True})["deployments"]
    check(result["resource_uuid"] == uuid, "Wrong deployment target")
    return result


def deploy_service(bench, uuid):
    activity = deploy(bench, uuid)["activity_id"]

    def finished():
        status = bench.api("GET", f"services/{uuid}/activities/{activity}")["status"]
        if status in ("queued", "in_progress"):
            return False
        check(status == "finished", "Service deployment failed")
        return True

    wait(finished, "service deployment", 120)


def web_action(bench, data, label, action):
    route = data.routes[label]
    group, uuid = route.split("/")
    row = web_container(data, label)
    if action == "stop":
        bench.api("POST", route + "/stop", 200, {})
        wait(lambda: not docker("ps", "-q", "--filter", "name=" + uuid)
             and bench.api("GET", route)["status"].startswith(("exited", "stopped")), "stopped workload", 60)
        return
    if group == "applications":
        if action == "start":
            deployment = bench.api("POST", route + "/start", 200, {})["deployment_uuid"]
        elif action == "deploy":
            deployment = deploy(bench, uuid)["deployment_uuid"]
        else:
            deployment = queue(bench, uuid, restart=True)
        history = data.deployments.setdefault(label, [])
        check(deployment and deployment not in history, "Deployment ID was reused")
        history.append(deployment)
        record = _terminal(bench, deployment)
        check(record["deployment_uuid"] == deployment, "Wrong deployment result")
    elif action == "deploy":
        deploy_service(bench, uuid)
    else:
        service_action(bench, uuid, action)
    verify_web(bench, data, label, row["State"]["StartedAt"] if row else None)


def databases(bench, data, report, action):
    before = containers(data)
    waiting = {}
    for engine in DATABASES:
        if engine not in data.routes:
            continue
        route = data.routes[engine]
        if action == "deploy":
            accepted = report.run(engine + " request deploy", deploy, bench, route.split("/")[1])
        else:
            accepted = report.run(engine + " request " + action, bench.api, "POST", route + "/" + action, 200, {})
        if accepted:
            waiting[engine] = before.get(engine, [])

    # Poll all engines together. One unavailable engine must not take a timeout from every other one.
    verified = 0
    end = time.monotonic() + 125
    while waiting and time.monotonic() < end:
        current = containers(data)
        for engine, previous in list(waiting.items()):
            rows = current.get(engine, [])
            if action == "stop":
                if rows:
                    continue
            else:
                if len(rows) != 1 or rows[0]["State"].get("Health", {}).get("Status", "healthy") != "healthy":
                    continue
                if any(old["State"]["StartedAt"] == rows[0]["State"]["StartedAt"] for old in previous):
                    continue
                if action == "deploy" and any(old["Id"] == rows[0]["Id"] for old in previous):
                    continue
            status = report.run(engine + " status", bench.api, "GET", data.routes[engine])
            wanted = ("exited", "stopped") if action == "stop" else ("running",)
            if not status:
                del waiting[engine]
            elif (status.get("status") or "").startswith(wanted):
                verified += 1
                del waiting[engine]
        if waiting:
            time.sleep(2)
    for engine in waiting:
        report.fail(engine + " " + action + " did not settle")
    report.line(f"database {action} verified {verified} of {len(DATABASES)}")
    return verified


def edit(bench, route):
    value = name()
    bench.api("PATCH", route, 200, {"description": value})
    check(bench.api("GET", route)["description"] == value, "Description was not saved")


def run_task(bench, data):
    row = web_container(data, "image")
    path = VOLUME + "/task-runs"
    old = _history(bench, data.task)
    bench.api("POST", data.task + "/execute", 200, {})

    def done():
        runs = _history(bench, data.task)
        if len(runs) > len(old) and runs[0].get("finished_at"):
            check(runs[0]["status"] == "success", "Task failed")
            return True

    wait(done, "new task result", 65)
    check(file_bytes(row, path) == b"done\n" * (len(old) + 1), "Task writes or volume changed")


def backup(bench, data):
    route = data.routes["postgresql"]
    uuid = route.split("/")[1]
    if data.schedule:
        check(postgres(uuid, backups.READ) == backups.BEFORE, "Stored row changed")
        old = [item["uuid"] for item in backups._executions(bench, data.schedule)]
        bench.api("PATCH", data.schedule, 200, {"backup_now": True})
    else:
        backups._write_row(uuid, "postgresql")
        data.schedule = backups._schedule(bench, route)
        old = []
    record, = backups._successful(bench, data.schedule, previous=old)
    backups._backup_file(record)


def exercise(bench, data, report, seed=False, edited=()):
    if not seed:
        for label, route in data.routes.items():
            if label not in edited:
                report.run("API edit " + label, edit, bench, route)
    if seed:
        databases(bench, data, report, "start")
    else:
        # Coolify replaces each running database container on deployment. Check its ID and start time.
        deployed = databases(bench, data, report, "deploy")
    for label, route in data.routes.items():
        if label in DATABASES:
            continue
        if seed:
            actions = ["deploy"] if route.startswith("applications/") else ["start"]
        else:
            actions = ["deploy", "restart", "stop", "start"]
        for action in actions:
            ok = report.run(label + " " + action, web_action, bench, data, label, action)
            if not seed and action == "deploy" and ok:
                deployed += 1
                report.line(label + " fresh deployment verified")
            if not ok and action == "stop":
                report.fail(label + " start blocked by stop")
                break
        report.line(label + " actions checked")
    if not seed:
        report.line(f"fresh deployments verified {deployed} of {len(data.routes)} PHP resources")
        for action in ("restart", "stop", "start"):
            databases(bench, data, report, action)
    if data.task:
        report.run("task and volume", run_task, bench, data)
    if "postgresql" in data.routes:
        report.run("database row and backup file", backup, bench, data)
