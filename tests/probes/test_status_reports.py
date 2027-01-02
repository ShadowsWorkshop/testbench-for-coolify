"""POST reports with the runner's normal Sentinel token to /api/v1/sentinel/push.

Use the local agent's unchanged /api/push-payload when available. For an older
agent that returns HTTP 404, read live Docker state in Coolify's Sentinel test
format. Delay delivery by holding the whole report. Deploy nginx to request
a separate direct Docker check on the same server.
"""

import json
import signal
import socket
import subprocess
import time
from datetime import datetime, timezone

import pytest

from ..bench import CheckFailed, check, docker, wait
from ..running import host, inspect, service
from ..workloads import healthy
from .test_databases import _database
from .test_image_reports import row_id
from .test_running_parts import REDIS, _cache, _part, _redis_port
from .test_status import POSTGRES, _app, _containers, _deployment, _location, _status, _uuid


def _stage(label, deadline, probe):
    """A probe returns only a safe reason to keep waiting, or None on success."""
    while True:
        reason = probe()
        if not reason:
            return
        if time.monotonic() >= deadline:
            raise CheckFailed(f"Sentinel {label}. {reason}")
        time.sleep(1)


def _agent():
    # Docker prints only the state and two fixed matches. This works even
    # during a restart, and never reads the whole environment into the test.
    template = ('{{.State.Status}} {{range .Config.Env}}'
                '{{if eq . "PUSH_ENABLED=false"}}mode {{end}}'
                '{{if eq . "PUSH_INTERVAL_SECONDS=600"}}interval {{end}}{{end}}')
    try:
        fields = docker("container", "inspect", "-f", template, "coolify-sentinel").split()
    except subprocess.CalledProcessError:
        return "missing or replaced", []
    states = ("created", "running", "paused", "restarting", "removing", "exited", "dead")
    return fields[0] if fields[0] in states else "other", fields[1:]


def _settings_pending():
    state, matches = _agent()
    if state != "running":
        return f"Container state {state}"
    different = [key for marker, key in (("mode", "PUSH_ENABLED"), ("interval", "PUSH_INTERVAL_SECONDS"))
                 if marker not in matches]
    if different:
        return "Container running. Missing or different " + ", ".join(different)


@pytest.fixture(scope="module", autouse=True)
def _sentinel(instance):
    # Validation can still be starting the first agent. A changed setting
    # queues a restart. The old container can exist until that job runs.
    route = f"servers/{host(instance)}/sentinel"
    settings = dict(is_sentinel_pull_enabled=True, sentinel_push_interval_seconds=600)
    before = instance.api("GET", route)
    check(before.get("is_sentinel_enabled"), "Sentinel 1/3. Local server reports Sentinel disabled")
    saved = {key: before[key] for key in settings}
    del before
    deadline = time.monotonic() + 86
    try:
        updated = instance.api("PATCH", route, 200, settings)
        for key, value in settings.items():
            check(updated.get(key) == value, f"Sentinel 1/3. PATCH did not save {key}")
        del updated
        _stage("1/3 container", deadline, lambda: None if docker(
            "ps", "-aq", "--filter", "name=^/coolify-sentinel$") else "Container missing after PATCH")
        _stage("2/3 container settings", deadline, _settings_pending)
        _first_report(instance, route, deadline)
        yield
    finally:
        instance.api("PATCH", route, 200, saved)
        instance.sentinel_source = None


@pytest.fixture(autouse=True)
def _limit():
    def expired(*_):
        raise CheckFailed("Actual: the status check did not finish in 60 seconds")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(60)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _authorization(bench):
    token = bench.api("GET", f"servers/{bench.server}/sentinel").get("sentinel_token")
    check(bool(token), "Control failed. The local server has no Sentinel token")
    return "Bearer " + token


def _pull(bench):
    # Send the header on stdin, as in PullSentinelReportJob. No report data
    # or headers go to a process argument, test message or file.
    result = subprocess.run(
        ["docker", "exec", "-i", "coolify-sentinel", "curl", "-sS", "--max-time", "3",
         "-w", "\\n%{http_code}", "-H", "@-", "http://127.0.0.1:8888/api/push-payload"],
        input="Authorization: " + _authorization(bench) + "\n", text=True, capture_output=True, timeout=6,
    )
    body, _, code = result.stdout.rpartition("\n")
    if result.returncode or not code.isdecimal():
        return 0, None
    if code != "200":
        return int(code), None
    try:
        report = json.loads(body)
    except ValueError:
        return 200, None
    return 200, report if isinstance(report, dict) and isinstance(report.get("payload"), dict) else None


def _docker_report():
    # Same five fields as tests/Support/LaravelGoLiveJobs/servers_containers.php:38,82.
    # Include stopped containers and TCP proxies. Never send a partial list.
    ids = docker("ps", "-aq", "--no-trunc").splitlines()
    check(ids, "Control failed. Docker returned an empty server")
    template = ('{"name":{{json .Name}},"state":{{json .State.Status}},'
                '"health_status":{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},'
                '"restart_count":{{.RestartCount}},"labels":{{json .Config.Labels}}}')
    lines = docker("container", "inspect", "-f", template, *ids).splitlines()
    check(len(lines) == len(ids), "Control failed. Docker returned a partial report")
    containers = [json.loads(line) for line in lines]
    for row in containers:
        row["name"] = row["name"].lstrip("/")
        row["labels"] = row["labels"] or {}
    return {"payload": {"containers": containers}}


def _first_report(bench, route, deadline):
    # A failed pull cannot update the heartbeat. StartSentinel has already
    # reserved the next scheduled pull for 590 s.
    try:
        docker("exec", "coolify-sentinel", "sh", "-c", "test 1 = 1")
        shell = "ok"
    except subprocess.CalledProcessError:
        shell = "unavailable"
    try:
        docker("exec", "coolify-sentinel", "curl", "--version")
    except subprocess.CalledProcessError:
        raise CheckFailed(f"Sentinel 3/3 first report. sh/test {shell}, curl unavailable") from None

    def endpoint():
        code, report = _pull(bench)
        if code == 404:
            image = docker("container", "inspect", "-f", "{{.Config.Image}}", "coolify-sentinel")
            tag = "1.1.5" if image.endswith(":1.1.5") else "other"
            bench.sentinel_source = f"Docker in Sentinel format (pull HTTP 404, tag {tag})"
        elif report is not None:
            bench.sentinel_source = "Sentinel pull"
        else:
            state, _ = _agent()
            return f"Container {state}, sh/test {shell}, curl available, pull HTTP {code or 'unavailable'}"

    _stage("3/3 report endpoint", deadline, endpoint)
    label = f"Sentinel 3/3 first report via {bench.sentinel_source}, sh/test {shell}, curl ok"
    before = bench.api("GET", route).get("sentinel_updated_at")
    # Leave room for the initial 10 s pull before changing any resources.
    # If it failed, send a fresh report by the same route the cases use.
    def arrived():
        stamp = bench.api("GET", route).get("sentinel_updated_at")
        return bool(stamp and stamp != before)

    if bench.sentinel_source == "Sentinel pull" and _within(min(15, deadline - time.monotonic()), arrived):
        return
    try:
        report = _snapshot(bench)
        _push(bench, report)
        if arrived():
            return
        # Both APIs can round two heartbeats in the same second to one value.
        time.sleep(1)
        _push(bench, report)
    except CheckFailed as error:
        raise CheckFailed(f"{label}. {error}") from None
    row = bench.api("GET", route)
    check("sentinel_updated_at" in row, f"{label}. sentinel_updated_at absent from API")
    check(row["sentinel_updated_at"], f"{label}. sentinel_updated_at empty after POST")
    check(row["sentinel_updated_at"] != before, f"{label}. sentinel_updated_at unchanged after POST")


def _snapshot(bench, *, running=(), absent=(), restarted=None):
    bench.step = "Read a complete report via " + bench.sentinel_source
    if bench.sentinel_source == "Sentinel pull":
        code, report = _pull(bench)
        check(report, f"Control failed. Sentinel pull returned HTTP {code or 'unavailable'} without a report")
    else:
        report = _docker_report()
    payload = report["payload"]
    containers = payload.get("containers")
    check((payload.get("snapshot") or {}).get("complete", True) and isinstance(containers, (list, dict)),
          "Control failed. Sentinel returned an incomplete container list")
    entries = containers.values() if isinstance(containers, dict) else containers
    rows = {row["name"]: row for row in entries}
    check(all(rows.get(item, {}).get("state") == "running" for item in running)
          and all(item not in rows for item in absent),
          "Control failed. The Sentinel container list differs from Docker before delivery")
    if restarted:
        check(rows[restarted].get("restart_count") == 1, "Control failed. Sentinel missed the single restart")
    return report


def _push(bench, report):
    bench.step = "Deliver the unchanged report to Coolify"
    headers = {"Authorization": _authorization(bench)}
    if report.get("version"):
        headers["X-Sentinel-Version"] = report["version"]
    response = bench.http.post("sentinel/push", headers=headers, json=report["payload"])
    check(response.status_code == 200, f"Actual: Coolify returned HTTP {response.status_code} for the report")


def _state(bench, route):
    value = (bench.api("GET", route).get("status") or "").split(":")[0]
    return value if value in ("running", "exited", "starting", "restarting", "degraded", "paused") else "other"


def _within(seconds, condition):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() >= end:
            return False
        time.sleep(0.4)
    return True


def _direct_check(bench):
    # Both deployment workers dispatch GetContainersStatus immediately after
    # success. Each caller also checks a visible effect of that job.
    site = _app(bench, _location(bench))
    _deployment(bench, site)
    return site


def test_PRPJ_20(bench):
    """Restore the public port of a running service database after its proxy disappears."""
    route, (cache, worker) = service(bench, "services:\n" + _cache() + _cache("worker"), "cache", "worker")
    part = _part(bench, route, "cache", "databases")
    sibling = _part(bench, route, "worker", "databases")
    port = 18687
    proxy = part.rsplit("/", 1)[1] + "-proxy"
    cache_name = cache["Name"].lstrip("/")
    worker_name = worker["Name"].lstrip("/")
    _push(bench, _snapshot(bench, running=[cache_name, worker_name]))
    _status(bench, sibling, "running", 8)
    _status(bench, part, "running", 8)
    bench.step = "Control. Publish the service database and verify a Redis reply"
    bench.api("PATCH", part, 200, {"is_public": True, "public_port": port})
    wait(lambda: _redis_port(port), "a reply from the public Redis port", 16)

    # Removing the sibling gives a visible acknowledgement of this exact report.
    bench.step = "Remove only the proxy of the public database and the separate control container"
    docker("rm", "-f", proxy, worker["Id"])
    check(not _redis_port(port), "Control failed. The removed proxy still answers")
    _push(bench, _snapshot(bench, running=[cache_name], absent=[worker_name, proxy]))
    _status(bench, sibling, "exited", 8)
    via_report = _within(4, lambda: _redis_port(port))
    status = _state(bench, part)
    _direct_check(bench)
    via_docker = _within(10, lambda: _redis_port(port))
    current = inspect(cache_name)
    same = bool(current and current["Id"] == cache["Id"] and current["State"]["Running"])
    check(via_docker and same, "Control failed. Direct inspection did not restore the same running Redis")
    check(via_report and status == "running",
          f"Actual: Sentinel shows Redis {status}. Public port answers after report {via_report}, "
          f"after direct inspection {via_docker}. The same Redis container stayed up. {bench.sentinel_source}")


def _pair(bench):
    # Each engine has its own sequence. Match normal API-created records even
    # if an earlier case used one engine more often. Only read the row numbers.
    pg = _database(bench, "postgresql", image=POSTGRES)
    redis = _database(bench, "redis", image=REDIS)
    for _ in range(8):
        left = row_id("standalone_postgresqls", _uuid(pg))
        right = row_id("standalone_redis", _uuid(redis))
        if left == right:
            return pg, redis
        if left < right:
            pg = _database(bench, "postgresql", image=POSTGRES)
        else:
            redis = _database(bench, "redis", image=REDIS)
    raise CheckFailed("Control failed. The two database sequences were too far apart")


def test_PRPJ_21(bench):
    """Mark a removed Redis as exited even when PostgreSQL has the same row number."""
    pg, redis = _pair(bench)
    control = _database(bench, "redis", image=REDIS)
    routes = (pg, redis, control)
    for route in routes:
        bench.api("POST", route + "/start", 200, {})
    bench.step = "Control. Check all three databases before removing the two Redis containers"
    for route in routes:
        healthy(_uuid(route))
    _push(bench, _snapshot(bench, running=[_uuid(route) for route in routes]))
    for route in routes:
        _status(bench, route, "running", 8)
    docker("rm", "-f", _uuid(redis), _uuid(control))
    _direct_check(bench)
    _status(bench, control, "exited", 20)
    direct = _state(bench, redis)
    _push(bench, _snapshot(bench, running=[_uuid(pg)], absent=[_uuid(redis), _uuid(control)]))
    _within(8, lambda: _state(bench, redis) == "exited")
    reported = _state(bench, redis)
    check(_state(bench, pg) == "running" and inspect(_uuid(pg))["State"]["Running"]
          and inspect(_uuid(redis)) is None and inspect(_uuid(control)) is None,
          "Control failed. Expected only PostgreSQL to remain running")
    check(direct == reported == "exited",
          f"Actual: both Redis containers are gone. Direct inspection shows the control exited and the "
          f"one sharing a number with PostgreSQL {direct}. Sentinel shows it {reported}. {bench.sentinel_source}")


def _one_restart(bench, limit):
    site = _app(bench, _location(bench), max_restart_count=limit)
    _deployment(bench, site)
    [cid] = _containers(bench, site)
    initial = _status(bench, site, "running", 10)
    row = inspect(cid)
    check(initial.get("max_restart_count") == limit and row["RestartCount"] == 0
          and row["HostConfig"]["RestartPolicy"]["Name"] in ("always", "unless-stopped"),
          "Control failed. Expected a fresh site with automatic restarts and the saved limit")
    bench.step = "Let the web process exit once after Docker arms the restart policy"
    started = datetime.fromisoformat(row["State"]["StartedAt"].replace("Z", "+00:00"))
    time.sleep(max(0, 10 - (datetime.now(timezone.utc) - started).total_seconds()))
    docker("exec", cid, "nginx", "-s", "quit")

    def restarted():
        current = inspect(cid)
        return current and current["RestartCount"] == 1 and current["State"]["Status"] == "running"

    wait(restarted, "one automatic restart of the same container", 8)
    name = row["Name"].lstrip("/")
    return site, cid, _snapshot(bench, running=[name], restarted=name)


def test_PRPJ_22(bench):
    """Keep a healthy replacement online when a late report says the old container hit its restart limit."""
    site, old, delayed = _one_restart(bench, 1)
    _deployment(bench, site)
    [new] = _containers(bench, site)
    bench.step = "Control. Check the clean release after deployment and direct inspection"
    current = _status(bench, site, "running", 10)
    row = inspect(new)
    check(old != new and row["State"]["Running"] and row["RestartCount"] == 0
          and current["restart_count"] == 0 and not current["restart_limit_reached"],
          "Control failed. The new release did not start with a clear restart count")
    _push(bench, delayed)
    bench.step = "Check whether a restart of the previous release stops the new release"
    _within(10, lambda: not (inspect(new) or {}).get("State", {}).get("Running"))
    row = inspect(new)
    up = bool(row and row["State"]["Running"])
    restarts = row["RestartCount"] if row else "missing"
    saved = bench.api("GET", site)
    count = int(saved.get("restart_count") or 0)
    limited = bool(saved.get("restart_limit_reached"))
    status = _state(bench, site)
    check(up and restarts == count == 0 and not limited and status == "running",
          f"Actual: after the old report, replacement running {up}, Docker restarts {restarts}. "
          f"Coolify shows {status}, restarts {count}, limit reached {limited}. {bench.sentinel_source}")


def _public_redis(port):
    # Standalone Redis asks for a password. That reply proves the port reaches Redis.
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1) as client:
            client.sendall(b"PING\r\n")
            return client.recv(64).startswith((b"-NOAUTH", b"+PONG"))
    except OSError:
        return False


def test_PRPJ_23(bench):
    """Keep public Redis reachable when a report from before its start arrives late."""
    port = 18688
    route = _database(bench, "redis", image=REDIS, is_public=True, public_port=port)
    uid = _uuid(route)
    proxy = uid + "-proxy"
    check(inspect(uid) is None, "Control failed. Redis started before the first report")
    delayed = _snapshot(bench, absent=[uid, proxy])
    bench.api("POST", route + "/start", 200, {})
    bench.step = "Control. Check Redis through the public port and confirm the live report"
    healthy(uid)
    wait(lambda: _public_redis(port), "a Redis reply through the database proxy", 12)
    original = inspect(uid)["Id"]
    # A live report repairs the missing standalone proxy. Wait for that work
    # to finish before delivering the older report. Overlapping jobs can drop.
    docker("rm", "-f", proxy)
    check(not _public_redis(port), "Control failed. The removed proxy still answers")
    _push(bench, _snapshot(bench, running=[uid], absent=[proxy]))
    _status(bench, route, "running", 8)
    wait(lambda: _public_redis(port), "the current report to restore the public port", 10)

    _push(bench, delayed)
    bench.step = "Check the database and its public port after the older report"
    _within(9, lambda: _state(bench, route) == "exited" and inspect(proxy) is None)
    status = _state(bench, route)
    replies = _public_redis(port)
    proxy_present = inspect(proxy) is not None
    row = inspect(uid)
    same = bool(row and row["Id"] == original and row["State"]["Running"])
    # Let a current report restore the port. Record both observations so a
    # recovery cannot hide an interruption and a missed recovery is visible.
    _push(bench, _snapshot(bench, running=[uid]))
    recovered = _within(10, lambda: _state(bench, route) == "running" and _public_redis(port))
    check(same and status == "running" and replies and proxy_present and recovered,
          f"Actual: same Redis still running {same}. Late report shows {status}, "
          f"proxy present {proxy_present}, public Redis replies {replies}. "
          f"Running and reachable after the next current report {recovered}. {bench.sentinel_source}")


def test_PRPJ_24(bench):
    """Keep the same 30-second grace period when a recently restarted container disappears."""
    site, cid, report = _one_restart(bench, 3)
    started = time.monotonic()
    _push(bench, report)
    wait(lambda: bench.api("GET", site).get("restart_count") == 1, "one saved restart", 7)
    bench.step = "Remove the web container just after its automatic restart"
    name = inspect(cid)["Name"].lstrip("/")
    docker("rm", "-f", cid)
    witness = _direct_check(bench)
    _status(bench, site, "degraded", 8)
    _status(bench, witness, "running", 6)
    [other] = _containers(bench, witness)
    other_name = inspect(other)["Name"].lstrip("/")
    # This second app had no restart. Its exit proves the same snapshot was applied.
    docker("rm", "-f", other)
    _push(bench, _snapshot(bench, absent=[name, other_name]))
    _status(bench, witness, "exited", 6)
    bench.step = "Compare the two status checks inside the restart grace period"
    status = _state(bench, site)
    elapsed = time.monotonic() - started
    check(elapsed < 30 and inspect(cid) is None,
          "Control failed. Could not compare both checks within the 30-second grace period")
    check(status == "degraded",
          f"Actual: {elapsed:.1f}s after reporting one restart, direct inspection showed degraded, "
          f"Sentinel shows {status}. The control with no restart shows exited. {bench.sentinel_source}")
