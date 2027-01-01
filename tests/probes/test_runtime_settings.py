"""Compare saved settings with the next deployment on the disposable runner."""
import json
import os
import re
import socket
import subprocess
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import DOCKERFILE, create, encoded, queue, set_marker
from ..running import database, host, inspect, proxy, service, skipped_start
from ..workloads import healthy
from .test_caddy import _start_caddy
from .test_compose_apps import deploy as _compose_deploy, part as _compose_part, register as _compose_register
from .test_maintenance import _http as _proxy_http
from .test_mounts import _matches, _mount
from .test_running_parts import _cache, _closed, _part, _redis_port, _restart, _web
from .test_static_sites import (_deploy as _deploy_replicas, _git_site, _hosts as _replica_routes,
                                _replica_app, _terminal, repository)

SECOND = 10 ** 9
MIB = 1024 ** 2
REDIS = "redis:7.4.7-alpine"
HTTP_HEALTH = dict(health_check_enabled=True, health_check_host="127.0.0.1", health_check_port="8080",
                   health_check_type="http", health_check_interval=1, health_check_timeout=3,
                   health_check_retries=20, health_check_start_period=0)


def _health_diagnostic(row, port):
    health = row["State"].get("Health") or {}
    status = health.get("Status")
    status = status if status in ("starting", "healthy", "unhealthy") else "unavailable"
    probes = health.get("Log") or []
    code = probes[-1].get("ExitCode") if probes else None
    code = code if type(code) is int else "unavailable"
    command = " ".join((row["Config"].get("Healthcheck") or {}).get("Test") or [])
    target = ("localhost" if "://localhost:" in command else
              "IPv4 loopback" if "://127.0.0.1:" in command else "other or missing")
    script = """
import http.client
import shutil
import subprocess
import sys

for host in ("localhost", "127.0.0.1"):
    client = http.client.HTTPConnection(host, int(sys.argv[1]), timeout=0.5)
    try:
        client.request("GET", "/")
        client.getresponse()
        answer = "answers"
    except (OSError, http.client.HTTPException):
        answer = "no reply"
    finally:
        client.close()
    print(answer)
for tool in ("curl", "wget"):
    if not shutil.which(tool):
        print("missing")
        continue
    for host in ("localhost", "127.0.0.1"):
        url = f"http://{host}:{sys.argv[1]}/"
        args = ["curl", "-sf", url] if tool == "curl" else ["wget", "-q", "-O", "/dev/null", url]
        try:
            result = subprocess.run(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1)
            print("answers" if result.returncode == 0 else "no reply")
        except subprocess.TimeoutExpired:
            print("no reply")
"""
    try:
        result = docker("exec", row["Id"], "python", "-c", script, str(port))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        result = ""
    match = re.fullmatch(r"(answers|no reply)\n(answers|no reply)\n"
                         r"(missing|(?:answers|no reply)\n(?:answers|no reply))\n"
                         r"(missing|(?:answers|no reply)\n(?:answers|no reply))", result)
    clients = "loopback answers and HTTP clients unavailable"
    if match:
        curl, wget = (match[i].replace("\n", "/") for i in (3, 4))
        clients = f"localhost {match[1]}, 127.0.0.1 {match[2]}, curl {curl}, wget {wget}"
    return f"health {status}, last probe exit {code}, target {target}, {clients}"


def _read(bench, route, fields):
    bench.step = "Read the saved settings through the API"
    row = bench.api("GET", route)
    settings = row.get("settings") or {}
    for key, expected in fields.items():
        if key == "domains":
            wanted = _domain_ports(expected)
            saved = _domain_ports(row.get("fqdn"))
            check(saved.keys() == wanted.keys(), "API readback differs for the domain set")
            overrides = row.get("domain_port_overrides")
            if isinstance(overrides, dict):
                saved.update(_domain_ports(",".join(overrides), overrides))
            for domain, port in saved.items():
                check(domain in wanted and (str(port) == str(wanted[domain])
                      or (port is None and not isinstance(overrides, dict))),
                      "API readback differs for a domain port")
            continue
        actual = row.get("fqdn", row.get(key)) if key == "url" else row.get(key, settings.get(key))
        check(str(actual) == str(expected), f"API readback differs for {key}")


def _domain_ports(value, overrides=None):
    domains = {}
    for domain in (value or "").split(","):
        if domain.strip():
            parts = urlsplit(domain.strip())
            domains[parts.scheme, parts.hostname, parts.path or "/"] = (
                overrides[domain] if overrides is not None else parts.port)
    return domains


def _save(bench, route, **fields):
    bench.step = "Save runtime settings"
    bench.api("PATCH", route, 200, fields)
    _read(bench, route, fields)


def _deploy(bench, route, old=None, expected="finished", health_port=None, timeout=45):
    app = route.split("/")[1]
    job = queue(bench, app)
    bench.step = "Wait for the deployment result"
    diagnostic = "no candidate container observed"
    last_sample = None

    def sample_health():
        nonlocal diagnostic, last_sample
        ids = docker("ps", "-a", "--filter", f"label=coolify.applicationUuid={app}",
                     "--format", "{{.ID}}").splitlines()
        for cid in ids:
            if old and old.startswith(cid):
                continue
            row = inspect(cid)
            if not row or not row["State"]["Running"]:
                continue
            health = row["State"].get("Health") or {}
            probes = health.get("Log") or []
            sample = (cid, health.get("Status"), probes[-1].get("End") if probes else None)
            if sample != last_sample:
                diagnostic = _health_diagnostic(row, health_port)
                last_sample = sample
            return

    def finished():
        status = bench.api("GET", "deployments/" + job)["status"]
        if health_port and status != expected:
            sample_health()
        if status in ("queued", "pending", "in_progress"):
            return False
        detail = f". {diagnostic}" if health_port else ""
        check(status == expected, f"Expected deployment state {expected}, got {status}{detail}")
        return True

    try:
        wait(finished, "the deployment result", timeout)
    except CheckFailed as error:
        if health_port and str(error).startswith("Expected the deployment result within"):
            raise CheckFailed(f"Deployment did not finish in time. {diagnostic}") from None
        raise
    if expected == "failed":
        return None
    bench.step = "Inspect the new running container"

    def container():
        ids = docker("ps", "--filter", f"label=coolify.applicationUuid={app}",
                     "--format", "{{.ID}}").splitlines()
        if len(ids) == 1:
            row = inspect(ids[0])
            if row and row["Id"] != old and row["State"]["Running"]:
                return row
        return None

    return wait(container, "one new running container", 8)


def _app(bench, **fields):
    host(bench)
    _, app, _, marker = create(bench)
    route = "applications/" + app
    health_enabled = fields.get("health_check_enabled")
    defaults = HTTP_HEALTH if health_enabled else dict(health_check_enabled=False)
    _save(bench, route, **(defaults | fields))
    return route, marker, _deploy(bench, route, health_port=8080 if health_enabled else None)


def _http(bench, hostname, marker):
    bench.step = "Read the application through the proxy"

    def reply():
        try:
            res = httpx.get("http://127.0.0.1/", headers={"Host": hostname},
                            timeout=2, trust_env=False)
            return res.status_code == 200 and res.text == marker
        except httpx.TransportError:
            return False

    wait(reply, "the deployment marker through the proxy", 12)


def _health(row):
    return row["Config"].get("Healthcheck") or {}


def _healthy(row):
    check(row["State"].get("Health", {}).get("Status") == "healthy",
          "Docker did not mark the new container healthy")


def _redis_ready(bench, **fields):
    route, _ = database(bench, "redis", REDIS, **fields)
    container = route.split("/")[1]
    bench.step = "Wait for the initial Redis start to finish"
    healthy(container)
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running Redis status", 20)
    # Match PRDB-09. A restart during the startup window can be dropped (#13176).
    time.sleep(10)
    return route, inspect(container)


def _redis_restart(bench, route, previous):
    bench.step = "Restart Redis after the API update"
    bench.api("POST", route + "/restart", 200, {})
    bench.step = "Inspect the restarted Redis container"

    container = route.split("/")[1]

    def restarted():
        row = inspect(container)
        if row and row["State"]["Running"] and row["State"]["StartedAt"] != previous["State"]["StartedAt"]:
            return row
        return None

    try:
        return wait(restarted, "Redis to start again", 35)
    except CheckFailed:
        if skipped_start(container):
            raise CheckFailed("The restart was skipped. The Docker settings could not be checked.") from None
        raise


def test_PRRT_01(bench):
    """Allow the saved HTTP 404 status in the health check after deployment."""
    route, _, old = _app(bench)
    _save(bench, route, **(HTTP_HEALTH | dict(health_check_path="/missing-prrt",
                                            health_check_return_code=404)))
    _healthy(_deploy(bench, route, old["Id"], health_port=8080))


def test_PRRT_02(bench):
    """Use newly saved health check response text in the Docker health check."""
    route, marker, old = _app(bench)
    _save(bench, route, **(HTTP_HEALTH | dict(health_check_path="/", health_check_response_text=marker)))
    row = _deploy(bench, route, old["Id"], health_port=8080)
    _healthy(row)
    bench.step = "Read the response text match in the Docker health check"
    check(marker in " ".join(_health(row).get("Test") or []),
          "The Docker health command does not contain the saved response text")


def test_PRRT_03(bench):
    """Keep serving the old proxy response when the new health check body does not match."""
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    route, marker, old = _app(bench, domains="http://" + hostname, health_check_enabled=True)
    _http(bench, hostname, marker)
    app = route.split("/")[1]
    new_marker = name()
    set_marker(bench, app, new_marker)
    bench.step = "Read the changed deployment marker through the API"
    envs = bench.api("GET", route + "/envs")
    check(any(row.get("key") == "TEST_MARKER" and row.get("value") == new_marker for row in envs),
          "API readback differs for the deployment marker")
    _save(bench, route, health_check_response_text=marker, health_check_retries=2)
    _deploy(bench, route, old["Id"], expected="failed", health_port=8080)
    bench.step = "Inspect the retained container"
    row = inspect(old["Id"])
    check(row and row["State"]["Running"], "The old container stopped after the failed update")
    _http(bench, hostname, marker)


def test_PRRT_04(bench):
    """Apply changed application health check interval and timeout in Docker."""
    route, _, old = _app(bench, health_check_enabled=True, health_check_timeout=2)
    _save(bench, route, health_check_interval=2, health_check_timeout=3)
    health = _health(_deploy(bench, route, old["Id"], health_port=8080))
    check(health.get("Interval") == 2 * SECOND and health.get("Timeout") == 3 * SECOND,
          "Docker health check interval or timeout differs from the saved settings")


def test_PRRT_05(bench):
    """Remove the Docker HTTP health check after disabling it on a running application."""
    route, _, old = _app(bench, health_check_enabled=True)
    _healthy(old)
    _save(bench, route, health_check_enabled=False)
    row = _deploy(bench, route, old["Id"], health_port=8080)
    check(not _health(row).get("Test") or _health(row)["Test"] == ["NONE"],
          "Docker still has an active health command")


def test_PRRT_06(bench):
    """Apply unlimited memory swap after a running application had a finite swap limit."""
    route, _, old = _app(bench, limits_memory="128m", limits_memory_swap="256m")
    check(old["HostConfig"]["MemorySwap"] == 256 * MIB, "The initial swap limit is missing")
    _save(bench, route, limits_memory_swap="-1")
    config = _deploy(bench, route, old["Id"])["HostConfig"]
    check(config["Memory"] == 128 * MIB and config["MemorySwap"] == -1,
          "Docker did not apply unlimited swap with the existing memory limit")


def test_PRRT_07(bench):
    """Apply changed CPU shares to a running application on redeploy."""
    route, _, old = _app(bench, limits_cpu_shares=512)
    check(old["HostConfig"]["CpuShares"] == 512, "The initial CPU shares are missing")
    _save(bench, route, limits_cpu_shares=768)
    config = _deploy(bench, route, old["Id"])["HostConfig"]
    check(config["CpuShares"] == 768, "Docker did not apply the changed CPU shares")


def test_PRRT_08(bench):
    """Publish the saved UDP port without creating a TCP mapping."""
    route, _, old = _app(bench)
    _save(bench, route, ports_mappings="127.0.0.1:18771:18771/udp")
    bindings = _deploy(bench, route, old["Id"])["HostConfig"]["PortBindings"] or {}
    check(bindings.get("18771/udp") == [{"HostIp": "127.0.0.1", "HostPort": "18771"}],
          "Docker did not bind the saved loopback UDP port")
    check("18771/tcp" not in bindings, "Docker published an additional TCP port")


def test_PRRT_09(bench):
    """Publish every port in the saved range with the matching target port."""
    route, _, old = _app(bench)
    _save(bench, route, ports_mappings="127.0.0.1:18772-18773:8079-8080")
    bindings = _deploy(bench, route, old["Id"])["HostConfig"]["PortBindings"] or {}
    for target, port in ((8079, "18772"), (8080, "18773")):
        check(bindings.get(f"{target}/tcp") == [{"HostIp": "127.0.0.1", "HostPort": port}],
              f"Docker did not bind the expected range member for target port {target}")


def test_PRRT_10(bench):
    """Apply changed Redis health check interval and timeout on restart."""
    route, old = _redis_ready(bench)
    _save(bench, route, health_check_interval=4, health_check_timeout=3)
    health = _health(_redis_restart(bench, route, old))
    check(health.get("Interval") == 4 * SECOND and health.get("Timeout") == 3 * SECOND,
          "Redis health check interval or timeout differs from the saved settings")


def test_PRRT_11(bench):
    """Apply changed Redis memory reservation on restart."""
    route, old = _redis_ready(bench, limits_memory="128m", limits_memory_reservation="32m")
    _read(bench, route, dict(limits_memory="128m", limits_memory_reservation="32m"))
    check(old["HostConfig"]["MemoryReservation"] == 32 * MIB, "The initial reservation is missing")
    _save(bench, route, limits_memory_reservation="64m")
    config = _redis_restart(bench, route, old)["HostConfig"]
    check(config["MemoryReservation"] == 64 * MIB, "Docker did not apply the new Redis memory reservation")


def test_PRRT_12(bench):
    """Pin an existing Redis database to the saved available CPU after restart."""
    route, old = _redis_ready(bench)
    cpu = str(min(os.sched_getaffinity(0)))
    _save(bench, route, limits_cpuset=cpu)
    config = _redis_restart(bench, route, old)["HostConfig"]
    check(config["CpusetCpus"] == cpu, "Docker did not apply the saved Redis CPU set")


def _file(bench, route, path, text):
    uuid = _mount(bench, route.split("/")[1], path, content=text)
    bench.step = "Read the saved file storage through the API"
    rows = bench.api("GET", route + "/storages")
    if isinstance(rows, dict):
        rows = rows.get("file_storages") or rows.get("data") or []
    check(any(row.get("uuid") == uuid and row.get("mount_path") == path
              and row.get("content") == text for row in rows), "The saved file storage differs")


def test_PRRT_13(bench):
    """Match literal quotes and a dollar sign in an HTTP health check response."""
    route, _, old = _app(bench)
    path = "/prrt-literal.txt"
    body = """ready "$PRRT_LITERAL" 'quoted'"""
    _file(bench, route, "/tmp" + path, body)
    _save(bench, route, **(HTTP_HEALTH | dict(health_check_path=path, health_check_response_text=body)))
    row = _deploy(bench, route, old["Id"], health_port=8080)
    bench.step = "Read the literal body bytes and Docker health status"
    check(_matches(row, "/tmp" + path, body), "The mounted response body changed")
    _healthy(row)


def test_PRRT_14(bench):
    """Replace an existing application network alias on redeploy."""
    first, second = name(), name()
    route, _, old = _app(bench, custom_network_aliases=first)
    _save(bench, route, custom_network_aliases=second)
    row = _deploy(bench, route, old["Id"])
    aliases = {alias for network in row["NetworkSettings"]["Networks"].values()
               for alias in network["Aliases"] or []}
    check(second in aliases and first not in aliases, "Docker still has the wrong network aliases")


def test_PRRT_15(bench):
    """Apply a changed custom DNS server on application redeploy."""
    route, _, old = _app(bench, custom_docker_run_options="--dns 192.0.2.53")
    _save(bench, route, custom_docker_run_options="--dns 192.0.2.54")
    row = _deploy(bench, route, old["Id"])
    check(row["HostConfig"]["Dns"] == ["192.0.2.54"], "Docker did not apply the changed DNS server")


def test_PRRT_16(bench):
    """Apply a changed custom PID limit on application redeploy."""
    route, _, old = _app(bench, custom_docker_run_options="--pids-limit 128")
    _save(bench, route, custom_docker_run_options="--pids-limit 256")
    row = _deploy(bench, route, old["Id"])
    check(row["HostConfig"]["PidsLimit"] == 256, "Docker did not apply the changed PID limit")


def test_PRRT_17(bench):
    """Keep the live container when a saved pre-deployment command exits with an error."""
    route, _, old = _app(bench)
    command = """printf '%s' 'pre ran' > /tmp/prrt-pre.txt; exit 7"""
    _save(bench, route, pre_deployment_command=command)
    _deploy(bench, route, expected="failed")
    bench.step = "Check that the old container ran the command and remains live"
    row = inspect(old["Id"])
    check(row and row["State"]["Running"], "The old container stopped after the pre-deployment error")
    check(_matches(row, "/tmp/prrt-pre.txt", "pre ran"), "The old container did not run the saved command")


def test_PRRT_18(bench):
    """Keep the new release after a saved post-deployment command runs and exits with an error."""
    route, _, old = _app(bench)
    command = """printf '%s' 'post ran' > /tmp/prrt-post.txt; exit 7"""
    _save(bench, route, post_deployment_command=command)
    row = _deploy(bench, route, old["Id"])
    bench.step = "Check the post-deployment marker on the live release"
    wait(lambda: _matches(row, "/tmp/prrt-post.txt", "post ran"), "the post-deployment marker", 10)


def test_PRRT_19(bench):
    """Apply the new shared memory size to an existing application on redeploy."""
    route, _, old = _app(bench, custom_docker_run_options="--shm-size 32m")
    _save(bench, route, custom_docker_run_options="--shm-size 64m")
    row = _deploy(bench, route, old["Id"])
    check(row["HostConfig"]["ShmSize"] == 64 * MIB, "Docker did not apply the changed shared memory size")


def test_PRRT_20(bench):
    """Apply a changed Redis CPU limit on restart."""
    route, old = _redis_ready(bench, limits_cpus="0.5")
    _save(bench, route, limits_cpus="0.75")
    row = _redis_restart(bench, route, old)
    check(row["HostConfig"]["NanoCpus"] == 750_000_000, "Docker did not apply the changed Redis CPU limit")


def test_PRRT_21(bench):
    """Remove a Redis CPU pin after clearing the saved CPU set."""
    cpu = str(min(os.sched_getaffinity(0)))
    route, old = _redis_ready(bench, limits_cpuset=cpu)
    check(old["HostConfig"]["CpusetCpus"] == cpu, "Docker did not apply the initial Redis CPU set")
    bench.step = "Clear the saved Redis CPU set"
    bench.api("PATCH", route, 200, {"limits_cpuset": None})
    row = bench.api("GET", route)
    check("limits_cpuset" in row and row["limits_cpuset"] in (None, ""), "API readback still has the CPU set")
    row = _redis_restart(bench, route, old)
    check(not row["HostConfig"]["CpusetCpus"], "Docker did not remove the Redis CPU pin")


def test_PRRT_22(bench):
    """Apply a changed restart policy to an existing service container."""
    first = "services:\n" + _web("web", name(), "    restart: unless-stopped\n")
    route, (old,) = service(bench, first, "web")
    next_compose = first.replace("unless-stopped", "on-failure:3")
    _save_compose(bench, route, next_compose, "on-failure:3")
    row, = _restart(bench, route, old)
    check(row["HostConfig"]["RestartPolicy"] == {"Name": "on-failure", "MaximumRetryCount": 3},
          "Docker did not apply the changed restart policy")


def _save_compose(bench, route, compose, fragment=None):
    bench.step = "Save the changed service Compose file"
    bench.api("PATCH", route, 200, {"docker_compose_raw": encoded(compose)})
    bench.step = "Read the saved service Compose file through the API"
    saved = bench.api("GET", route).get("docker_compose_raw")
    check(isinstance(saved, str) and (saved in (compose, encoded(compose)) or
                                     (fragment is not None and fragment in saved)),
          "The saved Compose file does not show the change")


def test_PRRT_23(bench):
    """Send noindex through the proxy after changing a running service domain."""
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    url = "http://" + hostname
    marker = name()
    route, (web,) = service(bench, "services:\n" + _web("web", marker), "web")
    part = _part(bench, route, "web")
    _save(bench, part, url=url)
    web, = _restart(bench, route, web)

    def page():
        reply = _proxy_http(hostname)
        return reply if reply and reply.status_code == 200 and reply.text == marker else None

    bench.step = "Read the original service response through the proxy"
    reply = wait(page, "the service marker through the proxy", 15)
    check("x-robots-tag" not in reply.headers, "The original service URL already sends a robots header")
    _save(bench, part, noindex_domains=[url])
    _restart(bench, route, web)
    bench.step = "Read the updated robots header through the proxy"
    wait(lambda: (reply := page()) is not None and reply.headers.get("x-robots-tag") == "noindex, nofollow",
         "the noindex header on the service response", 15)


def test_PRRT_24(bench):
    """Apply the new application memory reservation on redeploy."""
    route, _, old = _app(bench, limits_memory="128m", limits_memory_reservation="32m")
    _save(bench, route, limits_memory_reservation="64m")
    row = _deploy(bench, route, old["Id"])
    check(row["HostConfig"]["MemoryReservation"] == 64 * MIB,
          "Docker did not apply the changed application memory reservation")


def _two_ports(bench):
    host(bench)
    dockerfile = """FROM python:3.12.11-alpine3.22
RUN mkdir -p /srv/main /srv/ready && printf '%s' main > /srv/main/index.html && printf '%s' ready > /srv/ready/index.html
EXPOSE 8080 8081
CMD ["sh", "-c", "python -m http.server 8081 --directory /srv/ready & exec python -m http.server 8080 --directory /srv/main"]
"""
    _, app, _, _ = create(bench, dockerfile=dockerfile)
    return "applications/" + app


def test_PRRT_25(bench):
    """Use a changed HTTP health check port that serves a different body."""
    route = _two_ports(bench)
    _save(bench, route, **(HTTP_HEALTH | dict(ports_exposes="8080,8081", health_check_path="/",
                                            health_check_response_text="main")))
    old = _deploy(bench, route, health_port=8080)
    _save(bench, route, health_check_port="8081", health_check_response_text="ready")
    row = _deploy(bench, route, old["Id"], health_port=8081)
    bench.step = "Read the changed health port from Docker inspect"
    check(":8081/" in " ".join(_health(row).get("Test") or []), "The Docker health command did not change ports")
    _healthy(row)


def test_PRRT_26(bench):
    """Send each application domain to its own port after adding a second domain."""
    proxy(bench)
    route = _two_ports(bench)
    left, right = (name() + ".127.0.0.1.sslip.io" for _ in range(2))
    _save(bench, route, ports_exposes="8080,8081", health_check_enabled=False, domains=f"http://{left}:8080")
    old = _deploy(bench, route)
    _http(bench, left, "main")
    _save(bench, route, domains=f"http://{left}:8080,http://{right}:8081")
    _deploy(bench, route, old["Id"])
    _http(bench, left, "main")
    _http(bench, right, "ready")


def test_PRRT_27(bench):
    """Serve the index for a deep link after enabling SPA mode on a static site."""
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    marker = name()
    def page(status):
        reply = _proxy_http(hostname, "/example/deep-link")
        return reply if reply is not None and reply.status_code == status else None

    with repository(bench, {"index.html": marker}) as url:
        app = _git_site(bench, url, domains="http://" + hostname)
        route = "applications/" + app
        _save(bench, route, is_static=True, is_spa=False)
        old = _deploy(bench, route)
        _http(bench, hostname, marker)
        bench.step = "Read the deep link with SPA mode disabled"
        wait(lambda: page(404), "HTTP 404 for the deep link", 12)
        _save(bench, route, is_spa=True)
        _deploy(bench, route, old["Id"])
        bench.step = "Read the deep link with SPA mode enabled"
        wait(lambda: (reply := page(200)) is not None and reply.text == marker,
             "the index page at the deep link", 12)


def test_PRRT_28(bench):
    """Keep an IPv4-only application healthy after changing the health host to localhost."""
    route, _, old = _app(bench, health_check_enabled=True)
    _healthy(old)
    _save(bench, route, health_check_host="localhost")
    _healthy(_deploy(bench, route, old["Id"], health_port=8080))


def test_PRRT_29(bench):
    """Connect an existing Compose application to its predefined network on redeploy."""
    compose = "services:\n" + _web("web", name())
    with repository(bench, {"docker-compose.yaml": compose}) as url:
        app = _compose_register(bench, SimpleNamespace(url=url))
        route = "applications/" + app
        _save(bench, route, connect_to_docker_network=False)
        _compose_deploy(bench, app)
        row = _compose_part(bench, app)
        check("coolify" not in row["NetworkSettings"]["Networks"], "The predefined network was already connected")
        _save(bench, route, connect_to_docker_network=True)
        _compose_deploy(bench, app)
        row = _compose_part(bench, app)
        check("coolify" in row["NetworkSettings"]["Networks"], "The application did not join the predefined network")


def test_PRRT_30(bench):
    """Run the saved quoted post-deployment command on the named Compose service only."""
    compose = "services:\n" + _web("web", name()) + _web("worker", name())
    with repository(bench, {"docker-compose.yaml": compose}) as url:
        app = _compose_register(bench, SimpleNamespace(url=url))
        route = "applications/" + app
        _compose_deploy(bench, app)
        _save(bench, route, post_deployment_command_container="worker",
              post_deployment_command="""printf '%s' 'worker "$PRRT_ONLY"' > /tmp/prrt-target.txt""")
        _compose_deploy(bench, app)
        worker, web = (_compose_part(bench, app, part) for part in ("worker", "web"))
        bench.step = "Check that only the named service part has the hook file"
        check(_matches(worker, "/tmp/prrt-target.txt", 'worker "$PRRT_ONLY"'), "The named part lacks the hook marker")
        check(docker("exec", web["Id"], "sh", "-c", "test ! -e /tmp/prrt-target.txt && printf absent || printf present") == "absent",
              "The sibling part also ran the hook")


def test_PRRT_31(bench):
    """Make an existing service volume read-only without hiding its saved file."""
    mount = "    volumes:\n      - probe:/probe\n"
    compose = "services:\n" + _web("web", name(), mount) + "volumes:\n  probe:\n"
    route, (old,) = service(bench, compose, "web")
    docker("exec", old["Id"], "sh", "-c", "printf '%s' kept > /probe/prrt.txt")
    changed = compose.replace("probe:/probe", "probe:/probe:ro")
    _save_compose(bench, route, changed, "probe:/probe:ro")
    row, = _restart(bench, route, old)
    bench.step = "Read the retained file and the Docker mount mode"
    volume = next((entry for entry in row["Mounts"] if entry["Destination"] == "/probe"), {})
    check(volume.get("RW") is False, "Docker did not mount the volume read-only")
    check(_matches(row, "/probe/prrt.txt", "kept"), "The read-only mount lost its existing file")


def test_PRRT_32(bench):
    """Apply the saved service database timeout when public access is enabled again."""
    route, (cache,) = service(bench, "services:\n" + _cache(), "cache")
    part = _part(bench, route, "cache", "databases")
    port = 18774
    _save(bench, part, is_public=True, public_port=port)
    wait(lambda: _redis_port(port), "a Redis reply through the public proxy", 20)
    proxy_name = part.rsplit("/", 1)[1] + "-proxy"

    def configured(seconds):
        try:
            return f"proxy_timeout {seconds}s;" in docker("exec", proxy_name, "cat", "/etc/nginx/nginx.conf")
        except subprocess.CalledProcessError:
            return False

    bench.step = "Read the initial public proxy configuration"
    wait(lambda: configured(3600), "the default timeout in the proxy file", 15)
    _save(bench, part, public_port_timeout=7)
    _save(bench, part, is_public=False)
    bench.step = "Wait for the public database proxy to stop"
    wait(lambda: inspect(proxy_name) is None and _closed(port), "public proxy removal", 20)
    _save(bench, part, is_public=True, public_port=port)
    bench.step = "Read the saved timeout in the new proxy"
    wait(lambda: configured(7) and _redis_port(port), "the new proxy to load the saved timeout", 25)
    row = inspect(cache["Id"])
    check(row and row["State"]["Running"] and row["State"]["StartedAt"] == cache["State"]["StartedAt"],
          "Changing public access restarted the database container")
    bench.step = "Check that the idle Redis connection closes at the new timeout"
    identity = None
    stable_since = 0

    def stable_proxy():
        nonlocal identity, stable_since
        current = inspect(proxy_name)
        if not current or not current["State"]["Running"]:
            identity = None
            return None
        seen = current["Id"], current["State"]["StartedAt"]
        if identity != seen:
            identity, stable_since = seen, time.monotonic()
        return seen if time.monotonic() - stable_since >= 2 else None

    outcomes = []
    for _ in range(2):
        expected_proxy = wait(stable_proxy, "the same running proxy for 2s", 15)
        outcome = _redis_idle_timeout(port)
        if stable_proxy() != expected_proxy:
            outcome = "proxy restarted during the connection"
        outcomes.append(outcome)
    check("closed at the saved timeout" in outcomes, "Idle timeout checks: " + ", ".join(outcomes))


def _redis_idle_timeout(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
            client.sendall(b"*1\r\n$4\r\nPING\r\n")
            with client.makefile("rb") as stream:
                if stream.readline() != b"+PONG\r\n":
                    return "no PONG"
            started = time.monotonic()
            client.settimeout(12)
            if client.recv(1) != b"":
                return "unexpected data"
            elapsed = time.monotonic() - started
            return "closed at the saved timeout" if 5 <= elapsed <= 10 else "closed outside the expected window"
    except TimeoutError:
        return "connection did not close within the read timeout"
    except OSError:
        return "connection failed"


def test_PRRT_33(bench):
    """Remove generated Coolify metadata variables from the next application container."""
    route, _, old = _app(bench, include_coolify_default_variables=True)
    prefixes = ("COOLIFY_APP_NAME=", "COOLIFY_PROJECT_NAME=", "COOLIFY_ENVIRONMENT_NAME=", "COOLIFY_SERVER_IP=")
    check(any(item.startswith(prefixes) for item in old["Config"]["Env"]),
          "The first release did not have generated Coolify metadata variables")
    _save(bench, route, include_coolify_default_variables=False)
    row = _deploy(bench, route, old["Id"])
    bench.step = "Read generated keys from the new Docker environment"
    check(not any(item.startswith(prefixes) for item in row["Config"]["Env"]),
          "The new release still has generated Coolify metadata variables")


def test_PRRT_34(bench):
    """Apply a new HTTP basic auth username through the application proxy."""
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    password = name()
    route, marker, old = _app(bench, domains="http://" + hostname, is_http_basic_auth_enabled=True,
                              http_basic_auth_username="old-reader", http_basic_auth_password=password)

    def answered(user, status):
        reply = _proxy_http(hostname, auth=(user, password))
        return reply is not None and reply.status_code == status and (status != 200 or reply.text == marker)

    bench.step = "Verify the original account through the proxy"
    wait(lambda: answered("old-reader", 200), "an authenticated response with the old user", 15)
    _save(bench, route, http_basic_auth_username="new-reader")
    _deploy(bench, route, old["Id"])
    bench.step = "Check both usernames through the proxy"
    wait(lambda: answered("new-reader", 200) and answered("old-reader", 401),
         "the new user to work and the old user to be refused", 15)


def test_PRRT_35(bench):
    """Turn Docker init on for an existing application on redeploy."""
    route, _, old = _app(bench, custom_docker_run_options="--init=false")
    check(not old["HostConfig"].get("Init"), "Docker init was already enabled")
    _save(bench, route, custom_docker_run_options="--init=true")
    row = _deploy(bench, route, old["Id"])
    check(row["HostConfig"].get("Init") is True, "Docker did not enable init")


def test_PRRT_36(bench):
    """Remove an explicit retry limit after deleting the service restart policy."""
    base = "services:\n" + _web("web", name())
    route, (old,) = service(bench, base + "    restart: on-failure:3\n", "web")
    check(old["HostConfig"]["RestartPolicy"] == {"Name": "on-failure", "MaximumRetryCount": 3},
          "The initial restart policy is missing")
    _save_compose(bench, route, base)
    row, = _restart(bench, route, old)
    check(row["HostConfig"]["RestartPolicy"]["MaximumRetryCount"] == 0,
          "Docker kept the retry limit from the removed restart policy")


def _default_health_app(bench, ipv6):
    host(bench)
    dockerfile = DOCKERFILE
    if ipv6:
        instructions, command = DOCKERFILE.rsplit("CMD ", 1)
        args = json.loads(command)
        args[-1] = args[-1].removesuffix("h.HTTPServer(('',8080), h.SimpleHTTPRequestHandler).serve_forever()")
        args[-1] += """
import socket
import threading

class IPv6Server(h.HTTPServer):
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        super().server_bind()

ipv4 = h.HTTPServer(("0.0.0.0", 8080), h.SimpleHTTPRequestHandler)
ipv6 = IPv6Server(("::", 8080), h.SimpleHTTPRequestHandler)
threading.Thread(target=ipv6.serve_forever, daemon=True).start()
ipv4.serve_forever()
"""
        dockerfile = instructions + "CMD " + json.dumps(args) + "\n"
    _, app, _, _ = create(bench, dockerfile=dockerfile)
    route = "applications/" + app
    bench.step = "Read the new application's health check defaults"
    before = bench.api("GET", route)
    check(before.get("health_check_host") == "localhost", "The new application's health host is not localhost")
    check(before.get("health_check_enabled") is False, "The new application did not have its health check disabled")
    _save(bench, route, health_check_enabled=True)
    after = bench.api("GET", route)
    check(all(after.get(key) == value for key, value in before.items()
              if key.startswith("health_check_") and key != "health_check_enabled"),
          "Enabling the health check changed another health setting")
    return _deploy(bench, route, health_port=8080, timeout=90)


def test_PRRT_37(bench):
    """Deploy an IPv4-only application after enabling its default HTTP health check."""
    _healthy(_default_health_app(bench, ipv6=False))


def test_PRRT_38(bench):
    """Deploy a dual-stack application after enabling its default HTTP health check."""
    row = _default_health_app(bench, ipv6=True)
    _healthy(row)
    bench.step = "Check both fixture listeners from inside the container"
    code = """
import http.client

for host in ("127.0.0.1", "::1"):
    client = http.client.HTTPConnection(host, 8080, timeout=2)
    client.request("GET", "/")
    if client.getresponse().status != 200:
        raise SystemExit(1)
print("both answered")
"""
    try:
        answered = docker("exec", row["Id"], "python", "-c", code)
    except subprocess.CalledProcessError:
        answered = ""
    check(answered == "both answered", "Both IPv4 and IPv6 fixture listeners did not answer HTTP")


ROLLING_SERVER = """
import http.server
import os
import signal
import sys
import threading
import time
from pathlib import Path

marker = os.environ["TEST_MARKER"]
stream_done = threading.Event()
stream_done.set()

class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"partdone" if self.path == "/slow" else marker.encode()
        if self.path == "/slow":
            stream_done.clear()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.path == "/slow":
            try:
                self.wfile.write(body[:4])
                self.wfile.flush()
                deadline = time.monotonic() + 30
                while not Path("/tmp/prrt-release-response").exists() and time.monotonic() < deadline:
                    time.sleep(0.1)
                self.wfile.write(body[4:])
                self.wfile.flush()
            finally:
                stream_done.set()
        else:
            self.wfile.write(body)

def stop(signum, frame):
    trace = Path("/trace")
    if trace.is_dir():
        (trace / ("signal-" + marker)).write_text(signal.Signals(signum).name)
        time.sleep(2)
        (trace / ("done-" + marker)).write_text("completed")
    stream_done.wait(14)
    sys.exit(0)

signal.signal(signal.SIGUSR1, stop)
signal.signal(signal.SIGTERM, stop)
http.server.ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
"""


def _rolling_app(bench, grace, hostname=None, trace=False):
    host(bench)
    source = ("FROM python:3.12.11-alpine3.22\nEXPOSE 8080\nSTOPSIGNAL SIGUSR1\nCMD "
              + json.dumps(["python", "-c", ROLLING_SERVER]) + "\n")
    _, app, _, marker = create(bench, dockerfile=source)
    route = "applications/" + app
    fields = HTTP_HEALTH | dict(stop_grace_period=grace)
    if hostname:
        fields["domains"] = "http://" + hostname
    _save(bench, route, **fields)
    if trace:
        bench.api("POST", route + "/storages", 201,
                  dict(type="persistent", name="shutdown-trace", mount_path="/trace"))
    return route, marker, _deploy(bench, route, health_port=8080)


def test_PRRT_39(bench):
    """Deliver the image stop signal and let the old release finish its shutdown during a rollout."""
    route, marker, old = _rolling_app(bench, grace=7, trace=True)
    check(old["Config"].get("StopSignal") == "SIGUSR1" and old["Config"].get("StopTimeout") == 7,
          "The first release did not have the selected stop signal and grace time")
    set_marker(bench, route.split("/")[1], name())
    row = _deploy(bench, route, old["Id"], health_port=8080)
    bench.step = "Read the signal and shutdown completion written by the old container"
    check(_matches(row, "/trace/signal-" + marker, "SIGUSR1"), "The old release did not receive its image stop signal")
    check(_matches(row, "/trace/done-" + marker, "completed"), "The old release was stopped before it finished its shutdown")


def test_PRRT_40(bench):
    """Keep an open HTTP response and keep serving new requests during a healthy rolling update."""
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    route, old_marker, old = _rolling_app(bench, grace=18, hostname=hostname)
    _http(bench, hostname, old_marker)
    app = route.split("/")[1]
    new_marker = name()
    set_marker(bench, app, new_marker)
    try:
        with httpx.Client(timeout=12, trust_env=False, headers={"Host": hostname}) as client:
            bench.step = "Open a response on the old container before the rolling update"
            with client.stream("GET", "http://127.0.0.1/slow") as reply:
                chunks = reply.iter_raw(chunk_size=4)
                check(reply.status_code == 200 and next(chunks, None) == b"part",
                      "The old release did not begin streaming")
                job = queue(bench, app)
                bench.step = "Keep making successful proxy requests until the healthy release answers"

                def new_release():
                    response = client.get("http://127.0.0.1/", timeout=2)
                    check(response.status_code == 200 and response.text in (old_marker, new_marker),
                          "A request was lost or sent to the wrong application during the rollout")
                    return response.text == new_marker

                wait(new_release, "the healthy replacement through the proxy", 28)
                bench.step = "Finish the open response on the old release"
                docker("exec", old["Id"], "touch", "/tmp/prrt-release-response")
                check(b"".join(chunks) == b"done", "The rollout cut off the open response")
    except (httpx.TransportError, subprocess.CalledProcessError):
        raise CheckFailed("The proxy connection or its original container was lost during the rollout") from None
    _terminal(bench, job, stage="rolling update")


def _wait_for_hook(bench, stage):
    route, _, old = _app(bench)
    app = route.split("/")[1]
    command = ("touch /tmp/prrt-hook-entered; "
               "for attempt in $(seq 1 32); do "
               "if test -f /tmp/prrt-hook-release; then touch /tmp/prrt-hook-done; exit 0; fi; "
               "sleep 0.5; done; exit 7")
    _save(bench, route, **{stage + "_deployment_command": command})
    job = queue(bench, app)
    bench.step = f"Wait for the {stage}-deployment command to reach its gate"

    def entered():
        if stage == "pre":
            ids = [old["Id"]]
        else:
            ids = [cid for cid in docker("ps", "--filter", f"label=coolify.applicationUuid={app}",
                                        "--format", "{{.ID}}").splitlines() if not old["Id"].startswith(cid)]
        for cid in ids:
            try:
                docker("exec", cid, "test", "-f", "/tmp/prrt-hook-entered")
                return cid
            except subprocess.CalledProcessError:
                continue
        return None

    cid = wait(entered, "the hook to start", 35)
    bench.step = f"Read deployment status while the {stage}-deployment command is waiting"
    try:
        state = bench.api("GET", "deployments/" + job)["status"]
        expected = "in_progress" if stage == "pre" else "finished"
        check(state == expected, f"Expected {expected} while the {stage}-deployment command was waiting")
    finally:
        docker("exec", cid, "touch", "/tmp/prrt-hook-release")
    _terminal(bench, job, stage=stage + "-deployment hook")
    if stage == "post":
        bench.step = "Verify the post-deployment command completes on the live release"

        def done():
            try:
                docker("exec", cid, "test", "-f", "/tmp/prrt-hook-done")
                return True
            except subprocess.CalledProcessError:
                return False

        wait(done, "the completion marker from the post-deployment command", 8)


def test_PRRT_41(bench):
    """Keep the deployment in progress while the pre-deployment command is waiting."""
    _wait_for_hook(bench, "pre")


def test_PRRT_42(bench):
    """Finish the deployment and then let the waiting post-deployment command complete."""
    _wait_for_hook(bench, "post")


def test_PRRT_43(bench):
    """Apply ulimit, shared memory, capability, device and tmpfs options together."""
    route, _, old = _app(bench)
    options = ("--ulimit nofile=1024:2048 --shm-size=48m --cap-add=NET_ADMIN "
               "--device=/dev/null:/dev/prrt-null:r --tmpfs /run/prrt:rw,size=8388608")
    _save(bench, route, custom_docker_run_options=options)
    row = _deploy(bench, route, old["Id"])
    bench.step = "Inspect the options and read the actual process limit and mount"
    config = row["HostConfig"]
    check(config["ShmSize"] == 48 * MIB, "The combined options lost the shared memory size")
    check(bool({"NET_ADMIN", "CAP_NET_ADMIN"} & set(config["CapAdd"] or [])),
          "The combined options lost the added capability")
    check(any(device["PathInContainer"] == "/dev/prrt-null" and device["CgroupPermissions"] == "r"
              for device in config["Devices"] or []), "The combined options lost the read-only device")
    code = ("import os,resource,stat; v=os.statvfs('/run/prrt'); "
            "print(resource.getrlimit(resource.RLIMIT_NOFILE), v.f_blocks*v.f_frsize, "
            "stat.S_ISCHR(os.stat('/dev/prrt-null').st_mode))")
    check(docker("exec", row["Id"], "python", "-c", code) == "(1024, 2048) 8388608 True",
          "The process limit, tmpfs size or device differs from the saved options")


def test_PRRT_44(bench):
    """Serve the domain from every healthy replica after adding one replica."""
    proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    app = _replica_app(bench, count=2, hostname=hostname, load_balancer_strategy="round_robin")
    before = _deploy_replicas(bench, app, count=2)
    _save(bench, "applications/" + app, replicas=3)
    rows = _deploy_replicas(bench, app, count=3, previous=tuple(row["Id"] for row in before))
    for row in rows:
        _healthy(row)
    _replica_routes(bench, hostname, rows)


def test_PRRT_45(bench):
    """Restart a crashed service container and keep it stopped after a manual stop."""
    script = """
import signal
import sys
import time
from pathlib import Path

signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
gate = Path("/tmp/prrt-exit")
while not gate.exists():
    time.sleep(0.1)
gate.unlink()
sys.exit(7)
"""
    command = json.dumps(["python", "-c", script])
    compose = "services:\n" + _web("web", name(), f"    restart: unless-stopped\n    command: {command}\n")
    route, (old,) = service(bench, compose, "web")
    part = _part(bench, route, "web")
    bench.step = "Let the service run long enough for Docker to arm its restart policy"
    time.sleep(11)
    bench.step = "Ask the fixture's main process to exit with an error"
    docker("exec", old["Id"], "touch", "/tmp/prrt-exit")

    def restarted():
        row = inspect(old["Id"])
        return row if row and row["State"]["Running"] and row["RestartCount"] > old["RestartCount"] else None

    row = wait(restarted, "the same container to restart after the crash", 18)
    bench.step = "Stop the service part through the API"
    bench.api("POST", part + "/stop", 200, {})
    wait(lambda: (current := inspect(row["Id"])) and not current["State"]["Running"],
         "the container to stop on request", 18)
    time.sleep(4)
    stopped = inspect(row["Id"])
    check(stopped and not stopped["State"]["Running"] and stopped["RestartCount"] == row["RestartCount"],
          "Docker restarted a container after the manual stop")


def test_PRRT_46(bench):
    """Rotate a running service container's logs at the edited size and file count."""
    compose = "services:\n" + _web("web", name())
    route, (old,) = service(bench, compose, "web")
    logging = '    logging:\n      driver: json-file\n      options:\n        max-size: "8k"\n        max-file: "2"\n'
    _save_compose(bench, route, compose + logging, "max-size")
    row, = _restart(bench, route, old)
    conf = row["HostConfig"]["LogConfig"]
    check(conf["Type"] == "json-file" and {key: conf["Config"].get(key) for key in ("max-size", "max-file")}
          == {"max-size": "8k", "max-file": "2"}, "Docker did not apply both log limits")
    bench.step = "Write fixture logs through the running process log stream"
    docker("exec", row["Id"], "python", "-c",
           "f=open('/proc/1/fd/1','w'); f.write('prrt-first\\n'+('x'*3000+'\\n')*40+'prrt-last\\n'); f.close()")
    bench.step = "Check that the latest fixture log remains after rotation"
    latest = wait(lambda: logs if "prrt-last" in (logs := docker("logs", row["Id"])) else None,
                  "the final fixture log marker", 10)
    check("prrt-first" not in latest and len(latest) < 24 * 1024, "Docker kept logs beyond the configured rotation limits")


def test_PRRT_47(bench):
    """Keep quotes, equals signs and dollar signs in edited custom container labels."""
    route, _, old = _app(bench)
    key = "com.testbench.prrt.special"
    value = """value="$PRRT_LITERAL" 'single' = final"""
    _save(bench, route, is_container_label_readonly_enabled=False, is_container_label_escape_enabled=True)
    bench.step = "Save escaped labels with literal special characters"
    bench.api("PATCH", route, 200, {"custom_labels": encoded(f"{key}={value}")})
    row = _deploy(bench, route, old["Id"])
    check(row["Config"]["Labels"].get(key) == value, "Docker changed the special characters in the label")


def _special_auth(bench, start_proxy):
    start_proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    route, marker, old = _app(bench, domains="http://" + hostname)
    _http(bench, hostname, marker)
    user = "reader@example.test"
    password = name() + """ :$!'"\\=+#"""
    bench.step = "Save Basic authentication with special characters"
    bench.api("PATCH", route, 200, dict(is_http_basic_auth_enabled=True, http_basic_auth_username=user,
                                      http_basic_auth_password=password))
    _read(bench, route, dict(is_http_basic_auth_enabled=True, http_basic_auth_username=user))
    _deploy(bench, route, old["Id"])
    bench.step = "Verify real proxy requests with valid, missing and changed credentials"

    def accepted():
        valid = _proxy_http(hostname, auth=(user, password))
        missing = _proxy_http(hostname)
        wrong = _proxy_http(hostname, auth=(user, password + "x"))
        return (valid is not None and valid.status_code == 200 and valid.text == marker
                and missing is not None and missing.status_code == 401
                and wrong is not None and wrong.status_code == 401)

    wait(accepted, "the proxy to apply the exact credentials", 20)


def test_PRRT_48(bench):
    """Apply Basic authentication credentials with special characters through Traefik."""
    route = "servers/" + host(bench) + "/proxy"
    if (bench.api("GET", route).get("proxy_type") or "").upper() == "CADDY":
        bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
        wait(lambda: (row := inspect("coolify-proxy")) and row["State"]["Running"]
             and "traefik" in row["Config"]["Image"], "the Traefik proxy", 35)
    _special_auth(bench, proxy)


def test_PRRT_49(bench):
    """Apply Basic authentication credentials with special characters through Caddy."""
    _start_caddy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    route, marker, old = _app(bench, domains="http://" + hostname)
    _http(bench, hostname, marker)

    def credentials(row, phase, username, password):
        bench.step = "Save Caddy Basic authentication with " + phase
        bench.api("PATCH", route, 200, dict(is_http_basic_auth_enabled=True, http_basic_auth_username=username,
                                          http_basic_auth_password=password))
        _read(bench, route, dict(is_http_basic_auth_enabled=True, http_basic_auth_username=username))
        current = _deploy(bench, route, row["Id"])
        bench.step = "Check Caddy requests with " + phase
        outcome = ""

        def accepted():
            nonlocal outcome
            replies = [_proxy_http(hostname, auth=auth) for auth in
                       ((username, password), None, (username, password + "x"))]
            statuses = [reply.status_code if reply is not None else "no reply" for reply in replies]
            outcome = f"valid={statuses[0]}, absent={statuses[1]}, wrong={statuses[2]}"
            return statuses == [200, 401, 401] and replies[0].text == marker

        try:
            wait(accepted, "the Caddy authentication result", 12)
        except CheckFailed:
            raise CheckFailed("Caddy authentication did not match. " + outcome) from None
        return current

    plain = name()
    special = plain + """ :$!'"\\=+#"""
    old = credentials(old, "plain credentials", "reader", plain)
    old = credentials(old, "only password special characters", "reader", special)
    credentials(old, "username and password special characters", "reader@example.test", special)


def _failed_proxy_jobs(bench):
    if bench.php:
        return None
    try:
        jobs = bench.api("GET", "workers/failed-jobs").get("failed_jobs") or []
    except (CheckFailed, httpx.HTTPError):
        return None
    return {job["uuid"]: job["class"].rsplit("\\", 1)[-1] for job in jobs
            if job.get("uuid") and (job.get("class") or "").endswith(("StartDatabaseProxy", "StopDatabaseProxy"))}


def _proxy_snapshot(proxy_name):
    row = inspect(proxy_name)
    if not row:
        return None, None, False
    return row["Id"][:12], row["State"]["StartedAt"], row["State"]["Running"]


def _redis_wire_reply(port):
    with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
        try:
            client.sendall(b"*1\r\n$4\r\nPING\r\n")
            with client.makefile("rb") as stream:
                answer = stream.readline()
        except OSError:
            return "no Redis reply"
    if answer == b"+PONG\r\n":
        return "PONG"
    if answer.startswith(b"-NOAUTH "):
        return "NOAUTH"
    return "no Redis reply"


def _access_snapshot(bench, part, proxy_name, port, seconds):
    saved = bench.api("GET", part).get("is_public")
    _, _, running_proxy = _proxy_snapshot(proxy_name)
    try:
        redis_reply = _redis_wire_reply(port)
        port_state = "accepts TCP"
    except ConnectionRefusedError:
        redis_reply = "no Redis reply"
        port_state = "closed"
    except OSError:
        redis_reply = "unavailable"
        port_state = "unavailable"
    saved_state = str(saved).lower() if type(saved) is bool else "unavailable"
    detail = (f"At {seconds}s: saved is_public={saved_state}, proxy running={str(running_proxy).lower()}, "
              f"port {port_state}, Redis reply={redis_reply}")
    return saved is False and not running_proxy and port_state == "closed", detail


def _public_off(bench, capsys, port, delay=None, *, standalone=False, observe=60):
    if standalone:
        part, _ = _redis_ready(bench)
    else:
        route, _ = service(bench, "services:\n" + _cache(), "cache")
        part = _part(bench, route, "cache", "databases")
    _save(bench, part, is_public=True, public_port=port)
    proxy_name = part.rsplit("/", 1)[1] + "-proxy"
    bench.step = "Verify that the initial public Redis proxy answers"
    if standalone:
        def answers():
            try:
                return _redis_wire_reply(port) in ("PONG", "NOAUTH")
            except OSError:
                return False

        wait(answers, "a Redis reply through the public port", 20)
    else:
        wait(lambda: _redis_port(port), "a Redis reply through the public port", 20)
    baseline = _proxy_snapshot(proxy_name)
    failed_before = _failed_proxy_jobs(bench)
    if delay is not None:
        bench.step = "Change the timeout before turning public access off"
        bench.api("PATCH", part, 200, {"public_port_timeout": 7})
        if delay:
            time.sleep(delay)
    bench.step = "Turn off public access without clearing the saved port"
    bench.api("PATCH", part, 200, {"is_public": False})
    started = time.monotonic()
    if delay is not None:
        _read(bench, part, {"public_port_timeout": 7})
    bench.step = "Observe the public database proxy after disabling access"
    snapshots = []
    outcomes = []
    for seconds in range(0, observe + 1, 2):
        time.sleep(max(0, started + seconds - time.monotonic()))
        snapshot = _proxy_snapshot(proxy_name)
        snapshots.append((seconds, *snapshot))
        if seconds in (60, 180):
            outcomes.append(_access_snapshot(bench, part, proxy_name, port, seconds))
    failed_after = _failed_proxy_jobs(bench)
    errors = None if failed_before is None or failed_after is None else [
        kind for job, kind in failed_after.items() if job not in failed_before]
    transitions = [(seconds, cid, stamp, running) for i, (seconds, cid, stamp, running) in enumerate(snapshots)
                   if i == 0 or snapshots[i - 1][1:] != (cid, stamp, running)]
    detail = " / ".join(message for _, message in outcomes)
    with capsys.disabled():
        print(detail, flush=True)
        print(f"Proxy before off sequence {baseline}; 2s samples {snapshots}; new failed proxy jobs {errors}", flush=True)
    check(all(ok for ok, _ in outcomes),
          f"{detail}; proxy transitions {transitions[:8]}; new failed proxy jobs {errors}")


def test_PRRT_50(bench, capsys):
    """Close the service database port when public access is disabled immediately after a timeout edit."""
    _public_off(bench, capsys, port=18775, delay=0, observe=180)


def test_PRRT_51(bench, capsys):
    """Close the service database port when public access is disabled after a 15 second delay."""
    _public_off(bench, capsys, port=18776, delay=15)


def test_PRRT_52(bench, capsys):
    """Close the service database port after disabling public access without editing its timeout."""
    _public_off(bench, capsys, port=18777)


def test_PRRT_53(bench, capsys):
    """Close the standalone Redis port when public access is disabled after a timeout edit."""
    _public_off(bench, capsys, port=18778, delay=0, standalone=True)


def _username_route(bench, username, caddy=True, sibling=False, capsys=None):
    if caddy:
        _start_caddy(bench)
    else:
        route = "servers/" + host(bench) + "/proxy"
        if (bench.api("GET", route).get("proxy_type") or "").upper() == "CADDY":
            bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
            wait(lambda: (row := inspect("coolify-proxy")) and row["State"]["Running"]
                 and "traefik" in row["Config"]["Image"], "the Traefik proxy", 35)
        proxy(bench)
    hostname = name() + ".127.0.0.1.sslip.io"
    route, marker, old = _app(bench, domains="http://" + hostname)
    if sibling:
        sibling_host = name() + ".127.0.0.1.sslip.io"
        _, sibling_marker, _ = _app(bench, domains="http://" + sibling_host)
        _http(bench, sibling_host, sibling_marker)
    password = name()
    _http(bench, hostname, marker)
    bench.step = "Configure Basic authentication with a plain password"
    bench.api("PATCH", route, 200, dict(is_http_basic_auth_enabled=True, http_basic_auth_username=username,
                                      http_basic_auth_password=password))
    _read(bench, route, dict(is_http_basic_auth_enabled=True, http_basic_auth_username=username))
    row = _deploy(bench, route, old["Id"])
    bench.step = "Read the proxy response after changing the Basic auth username"
    last = []

    def replies():
        responses = [_proxy_http(hostname, auth=auth) for auth in
                     ((username, password), None, (username, password + "x"))]
        last[:] = [reply.status_code if reply is not None else "no reply" for reply in responses]
        return last == [200, 401, 401] and responses[0].text == marker

    if sibling:
        replies()
        bench.step = "Read the other application while the dotted username label is present"
        labels = row["Config"]["Labels"]
        check(any(key.endswith((".basic_auth." + username, ".basicauth." + username)) for key in labels),
              "The first application has no dotted auth label")
        _http(bench, sibling_host, sibling_marker)
        replies()
        with capsys.disabled():
            print(f"Sibling answered HTTP 200; dotted-user site valid={last[0]}, absent={last[1]}, wrong={last[2]}.",
                  flush=True)
        return
    try:
        wait(replies, "authenticated success and two Basic auth challenges", 18)
    except CheckFailed:
        raise CheckFailed(f"Basic auth responses: valid={last[0]}, absent={last[1]}, wrong={last[2]}") from None


def test_PRRT_54(bench):
    """Keep the Caddy domain accessible with a dot in the Basic auth username."""
    _username_route(bench, "first.last")


def test_PRRT_55(bench):
    """Allow an at sign without a dot in the Caddy Basic auth username."""
    _username_route(bench, "reader@example")


def test_PRRT_56(bench, capsys):
    """Keep a sibling Caddy domain accessible while another uses a dotted Basic auth username."""
    _username_route(bench, "first.last", sibling=True, capsys=capsys)


def test_PRRT_57(bench):
    """Allow the same dotted Basic auth username through Traefik."""
    _username_route(bench, "first.last", caddy=False)
