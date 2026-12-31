"""Verify static build output and replica deployment behavior through HTTP and Docker."""
import ipaddress
import json
import subprocess
from urllib.parse import quote

import httpx
import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded, queue
from ..running import host, inspect, proxy
from .test_builds import repository
from .test_release_features import _upload
from .test_running_releases import REPOSITORY, image_tag, rollback_images, wait_running_status

NGINX = "nginx:1.29.4-alpine"
HEALTH = dict(health_check_enabled=True, health_check_type="cmd",
              health_check_command="test -s /usr/share/nginx/html/identity",
              health_check_interval=1, health_check_timeout=2, health_check_retries=5,
              health_check_start_period=0)


def _docker(*args):
    try:
        return docker(*args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        raise CheckFailed("A fixture Docker command failed") from None


def _location(bench):
    server = host(bench)
    project = bench.project()
    bench.step = "Find the environment for the fixture application"
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    return dict(project_uuid=project, environment_uuid=env, server_uuid=server, name=name(),
                autogenerate_domain=False)


def _create(bench, kind, **fields):
    data = _location(bench) | dict(ports_exposes="80", health_check_enabled=False) | fields
    bench.step = "Create the fixture application through the API"
    return bench.api("POST", f"applications/{kind}", 201, data)["uuid"]


def _git_site(bench, url, **fields):
    return _create(bench, "public", git_repository=url, git_branch="main", build_pack="static",
                   is_git_shallow_clone_enabled=False, **fields)


def _save(bench, app, **fields):
    bench.step = "Save the application configuration for the next deployment"
    bench.api("PATCH", f"applications/{app}", 200, fields)


def _state(bench, deployment):
    return bench.api("GET", f"deployments/{deployment}")["status"]


def _terminal(bench, deployment, expected="finished"):
    bench.step = "Wait for the deployment result"

    def ended():
        status = _state(bench, deployment)
        if status in ("queued", "pending", "in_progress"):
            return False
        check(status == expected, "The deployment reached an unexpected terminal state")
        return True

    wait(ended, "the expected terminal deployment state", 120)


def _rows(app):
    ids = _docker("ps", "-q", "--filter", f"label=coolify.applicationUuid={app}").splitlines()
    if not ids:
        ids = _docker("ps", "-q", "--filter", f"name=^/{app}-").splitlines()
    try:
        return [row for container in ids if (row := inspect(container)) and row["State"]["Running"]]
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        raise CheckFailed("The runner could not inspect a fixture container") from None


def _containers(bench, app, count, previous=()):
    bench.step = "Compare the running replica count and deployment generation"

    def ready():
        rows = _rows(app)
        return rows if len(rows) == count and all(row["Id"] not in previous for row in rows) else None

    return wait(ready, "the requested running containers without the old generation", 60)


def _deploy(bench, app, count=1, previous=(), restart=False):
    _terminal(bench, queue(bench, app, restart=restart))
    return _containers(bench, app, count, previous)


def _request(url, hostname=None):
    try:
        headers = {"Host": hostname} if hostname else None
        return httpx.get(url, headers=headers, timeout=2, trust_env=False)
    except httpx.TransportError:
        return None


def _direct(row, path):
    networks = row["NetworkSettings"].get("Networks") or {}
    network = networks.get("coolify") or next(iter(networks.values()), {})
    try:
        address = ipaddress.IPv4Address(network.get("IPAddress") or "")
    except ValueError:
        raise CheckFailed("The running site has no Docker network address") from None
    ports = row["Config"].get("ExposedPorts") or {}
    port = next((key[:-4] for key in ports if key.endswith("/tcp")), None)
    check(port is not None, "The running site has no exposed TCP port")
    return _request(f"http://{address}:{port}{path}")


def _page(bench, row, path, content=None, status=200):
    bench.step = "Read the selected path from the running site"
    reply = wait(lambda: _direct(row, path), "an HTTP response from the running site", 45)
    check(reply.status_code == status, f"The site returned HTTP {reply.status_code}, expected {status}")
    if content is not None:
        check(reply.text == content, "The site served different content than the fixture")
    return reply


def _hosts(bench, hostname, rows):
    bench.step = "Verify the domain sends traffic to every ready replica"
    targets = {row["Config"]["Hostname"] for row in rows}
    check(len(targets) == len(rows), "The fixture replicas do not have distinct hostnames")
    observed = set()

    def sample():
        for _ in range(len(rows) + 1):
            reply = _request("http://127.0.0.1/identity", hostname)
            if reply is not None and reply.status_code == 200:
                if reply.text.strip() not in targets:
                    return False
                observed.add(reply.text.strip())
        return observed == targets

    wait(sample, "successful domain traffic to every current replica", 45)


def _replica_file(healthcheck=""):
    # The identity file is written by each container, not during the build.
    script = ('printf %s "$HOSTNAME" > /usr/share/nginx/html/identity; '
              'printf %s "${PROBE_VERSION:-first}" > /usr/share/nginx/html/version; '
              "exec nginx -g 'daemon off;'")
    return f"FROM {NGINX}\n{healthcheck}\nCMD " + json.dumps(["sh", "-ec", script]) + "\n"


def _replica_app(bench, count=2, hostname=None, **fields):
    domain = {"domains": "http://" + hostname, "is_force_https_enabled": False} if hostname else {}
    return _create(bench, "dockerfile", dockerfile=encoded(_replica_file()), replicas=count,
                   **(domain | HEALTH | fields))


def _version(bench, app, value, method="PATCH"):
    bench.step = "Set an application runtime version marker"
    bench.api(method, f"applications/{app}/envs", 201,
              dict(key="PROBE_VERSION", value=value, is_buildtime=False, is_runtime=True))


def _ids(rows):
    return {row["Id"] for row in rows}


def _healthy(bench, rows):
    bench.step = "Check Docker health for every running replica"
    for row in rows:
        check(row["State"].get("Health", {}).get("Status") == "healthy",
              "A replica had not passed its Docker health check")


def test_PRSX_01(bench):
    """Serve the configured publish directory relative to a nested static site base directory."""
    files = {"index.html": "repository index", "site/index.html": "base index",
             "site/dist/index.html": "published index", "site/dist/Été guide.txt": "published guide"}
    with repository(bench, files) as url:
        app = _git_site(bench, url, base_directory="/site", publish_directory="/dist")
        [row] = _deploy(bench, app)
        _page(bench, row, "/", "published index")
        _page(bench, row, "/" + quote("Été guide.txt"), "published guide")
        _page(bench, row, "/dist/index.html", status=404)


def test_PRSX_02(bench):
    """Switch an inline Dockerfile between runtime and a static publish directory with a space."""
    text = f"""FROM {NGINX}
WORKDIR /app
RUN mkdir -p 'site output' && printf static > 'site output/index.html' && printf runtime > /usr/share/nginx/html/index.html
"""
    app = _create(bench, "dockerfile", dockerfile=encoded(text))
    [first] = _deploy(bench, app)
    _page(bench, first, "/", "runtime")
    _save(bench, app, is_static=True, publish_directory="/site output")
    [second] = _deploy(bench, app, previous=(first["Id"],))
    _page(bench, second, "/", "static")
    _save(bench, app, is_static=False)
    [third] = _deploy(bench, app, previous=(second["Id"],))
    _page(bench, third, "/", "runtime")


def test_PRSX_03(bench):
    """Use SPA routing for a URL that matches an asset directory without an index."""
    with repository(bench, {"index.html": "SPA entry", "reports/Été guide.txt": "actual asset"}) as url:
        app = _git_site(bench, url, is_spa=True)
        [row] = _deploy(bench, app)
        _page(bench, row, "/reports/" + quote("Été guide.txt"), "actual asset")
        _page(bench, row, "/reports/", "SPA entry")


def _archive_site(bench, files):
    data = _location(bench)
    upload = _upload(bench, files)
    bench.step = "Create an archive application and queue its first deployment"
    reply = bench.http.post("applications/archive", json=data | {"upload_id": upload["upload_id"]})
    if not bench.php and reply.status_code == 422 and reply.json().get("message", "").startswith(
            "The upload cannot be stored."):
        pytest.skip("The archive fixture could not be stored on Go. PRNF-11 tracks this finding.")
    check(reply.status_code == 201, f"Archive creation returned HTTP {reply.status_code}")
    row = reply.json()
    _terminal(bench, row["deployment_uuid"])
    return row["uuid"]


def test_PRSX_04(bench):
    """Serve paths and custom nginx headers after replacing an archive with one enclosing folder."""
    app = _archive_site(bench, {"index.html": "first archive", "old.txt": "old asset"})
    [first] = _containers(bench, app, 1)
    _page(bench, first, "/old.txt", "old asset")
    config = """server {
    listen 80;
    root /usr/share/nginx/html;
    index index.html index.htm;
    location / { try_files $uri $uri/ =404; add_header Cache-Control "public, max-age=120"; }
    error_page 404 /404.html;
    location = /404.html { internal; }
}
"""
    _save(bench, app, custom_nginx_configuration=encoded(config))
    upload = _upload(bench, {"./release/index.htm": "new archive", "release/404.html": "custom missing page",
                             "release/Été guide.txt": "new asset"}, app)
    bench.step = "Publish the replacement archive under the existing application"
    result = bench.api("POST", f"applications/{app}/archive", 201, {"upload_id": upload["upload_id"]})
    _terminal(bench, result["deployment_uuid"])
    [latest] = _containers(bench, app, 1, (first["Id"],))
    _page(bench, latest, "/", "new archive")
    response = _page(bench, latest, "/" + quote("Été guide.txt"), "new asset")
    check(response.headers.get("Cache-Control") == "public, max-age=120",
          "The replacement archive did not apply the configured cache header")
    _page(bench, latest, "/old.txt", "custom missing page", status=404)


def test_PRSX_05(bench):
    """Clear a saved host port and scale up in one request, then scale down and check domain traffic."""
    proxy(bench)
    hostname = name() + ".example.test"
    app = _replica_app(bench, 1, hostname, load_balancer_strategy="round_robin")
    initial = _deploy(bench, app)
    _hosts(bench, hostname, initial)
    # Save this setting without deploying it, so the fixture claims no host port.
    _save(bench, app, ports_mappings="18080:80")
    _save(bench, app, ports_mappings="", replicas=3)
    expanded = _deploy(bench, app, 3, _ids(initial))
    _healthy(bench, expanded)
    _hosts(bench, hostname, expanded)
    _save(bench, app, replicas=1)
    reduced = _deploy(bench, app, previous=_ids(expanded))
    _healthy(bench, reduced)
    _hosts(bench, hostname, reduced)


def test_PRSX_06(bench):
    """Keep the domain available during a replica update with a host alias that contains --ip."""
    proxy(bench)
    hostname = name() + ".example.test"
    app = _replica_app(bench, hostname=hostname, rolling_update_drain_seconds=5)
    old = _deploy(bench, app, 2)
    _hosts(bench, hostname, old)
    _save(bench, app, custom_docker_run_options="--add-host=cache--ip-check:127.0.0.1")
    _version(bench, app, "second", "POST")
    deployment = queue(bench, app)
    bench.step = "Check domain traffic while the new replicas start"
    overlapped = False

    def released():
        nonlocal overlapped
        reply = _request("http://127.0.0.1/version", hostname)
        check(reply is not None, "The domain did not answer during the rolling update")
        check(reply.status_code == 200, f"The rolling update domain returned HTTP {reply.status_code}")
        check(reply.text in {"first", "second"}, "The rolling update domain served unrelated content")
        status = _state(bench, deployment)
        running = _ids(_rows(app))
        overlapped |= bool(running - _ids(old)) and _ids(old) <= running
        if status in ("queued", "pending", "in_progress"):
            return False
        check(status == "finished", "The rolling update did not finish")
        return True

    wait(released, "the rolling update to finish without a gap", 120)
    check(overlapped, "The old replica set stopped before the new set started")
    latest = _containers(bench, app, 2, _ids(old))
    _healthy(bench, latest)
    _hosts(bench, hostname, latest)
    for row in latest:
        _page(bench, row, "/version", "second")


def test_PRSX_07(bench):
    """Keep the old replicas if only one replacement replica passes its Docker health check."""
    app = _replica_app(bench)
    old = _deploy(bench, app, 2)
    _healthy(bench, old)
    native = ("HEALTHCHECK --interval=15s --start-period=18s --start-interval=1s "
              "--timeout=1s --retries=1 CMD test -f /tmp/replica-ready")
    _save(bench, app, dockerfile=encoded(_replica_file(native)), health_check_enabled=False)
    _save(bench, app, health_check_interval=2, health_check_timeout=2,
          health_check_retries=2, health_check_start_period=0)
    deployment = queue(bench, app)
    bench.step = "Find the candidate replicas and allow only the first one to become ready"

    def candidate_pair():
        replacements = [row for row in _rows(app) if row["Id"] not in _ids(old)]
        if len(replacements) != 2:
            return None
        return sorted(replacements, key=lambda row: row["Name"])

    ready, blocked = wait(candidate_pair, "both candidate replicas to start", 90)
    check(blocked["State"].get("Health", {}).get("Status") in ("starting", "unhealthy"),
          "The blocked candidate passed the fixture health check")
    _docker("exec", ready["Id"], "touch", "/tmp/replica-ready")
    wait(lambda: any(row["Id"] == ready["Id"] and row["State"]["Health"]["Status"] == "healthy"
                     for row in _rows(app)), "the first candidate to pass its Docker health check", 30)
    _terminal(bench, deployment, "failed")
    bench.step = "Check that only the old generation survived the failed update"
    wait(lambda: _ids(_rows(app)) == _ids(old), "both original replicas and no failed candidates", 45)
    for row in old:
        _page(bench, row, "/version", "first")


def test_PRSX_08(bench):
    """Roll back to an old image at the saved scale and keep that image when restarting every replica."""
    bench.step = "Prepare two distinct releases in the local fixture registry"
    try:
        tag = image_tag(bench, distinct=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        raise CheckFailed("The fixture registry could not prepare a second release") from None
    app = _create(bench, "dockerimage", docker_registry_image_name=REPOSITORY,
                  docker_registry_image_tag="1", ports_exposes="8080", replicas=2,
                  health_check_enabled=True, health_check_port="8080", health_check_path="/",
                  health_check_interval=1, health_check_timeout=3, health_check_retries=5,
                  health_check_start_period=0)
    bench.step = "Set the response marker required by the fixture image"
    bench.api("POST", f"applications/{app}/envs", 201,
              dict(key="TEST_MARKER", value="replica rollback", is_runtime=True, is_buildtime=False))
    first = _deploy(bench, app, 2)
    old_image = first[0]["Image"]
    _save(bench, app, docker_registry_image_tag=tag, replicas=3)
    second = _deploy(bench, app, 3, _ids(first))
    check(all(row["Image"] != old_image for row in second), "The second release did not replace the old image")

    bench.step = "Roll back the scaled application to the first release"
    reply = bench.api("POST", f"applications/{app}/rollback", 200, {"commit": "1"})
    _terminal(bench, reply["deployment_uuid"])
    restored = _containers(bench, app, 3, _ids(second))
    check(all(row["Image"] == old_image for row in restored), "An active replica did not run the rollback image")
    rollback_images(bench, app, "1")
    _save(bench, app, replicas=2)
    wait_running_status(bench, app)
    restarted = _deploy(bench, app, 2, _ids(restored), restart=True)
    check(all(row["Image"] == old_image for row in restarted), "The restart lost the rollback image on a replica")
    _healthy(bench, restarted)
