"""Check what happens to other containers and stored data during a resource action."""

import signal
import subprocess
import time

import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded
from ..running import inspect, running, service
from .test_config_roundtrip import _changed, _snapshot
from .test_copies import (_mv_clone, _mv_command, _mv_get_file, _mv_put_file,
                         _mv_separate_volumes, _mv_volume_at)
from .test_running_backups import _file_exists
from .test_running_parts import REDIS, _part, _status, _stop
from .test_service_edits import _edit
from .test_status import NGINX, _location


@pytest.fixture(autouse=True)
def _case_budget():
    def expired(signum, frame):
        raise CheckFailed("The resource action did not finish in time")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(95)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _state(bench, route, *containers):
    children = ["storages", "envs"]
    if route.startswith("services/"):
        children += ["applications", "databases"]
    return _snapshot(bench, route, containers, children, {})


def _copied_volume(bench, clone, mount, original, filename, marker=None):
    bench.step = "Confirm the copy has its own volume and wait for the control file"
    rows = bench.api("GET", clone + "/storages")["persistent_storages"]
    matches = [row["name"] for row in rows if row["mount_path"] == mount]
    check(len(matches) == 1 and original and matches[0] != original, "No independent volume on the copy")
    target = matches[0]

    def present():
        if target not in _mv_command("volume", "ls", "-q").splitlines():
            return False
        try:
            script = 'test -s "$1"' if marker is None else 'cat "$1"'
            result = docker("run", "--rm", "--mount", f"type=volume,source={target},target=/copy,readonly",
                            "--entrypoint", "sh", NGINX, "-c", script, "check", "/copy/" + filename)
        except subprocess.CalledProcessError:
            return False
        return marker is None or result == marker

    wait(present, "the control file in the copied volume", 40)
    return target


def test_PRCR_14(bench):
    """Keep a worker stopped when copying the running web container's volume."""
    route, (web, worker) = service(bench, f"""services:
  web:
    image: {NGINX}
    volumes:
      - uploads:/probe
  worker:
    image: {NGINX}
    command: ["sleep", "3600"]
volumes:
  uploads: {{}}
""", "web", "worker")
    marker = name()
    _mv_put_file(web, marker)
    web_name, worker_name = (row["Name"].lstrip("/") for row in (web, worker))
    _stop(bench, _part(bench, route, "worker"), worker_name)
    _status(bench, route, "degraded")
    before = _state(bench, route, web_name)
    check(_mv_get_file(web) == marker, "Stopping the worker lost the web control file")

    # CloneVolumeDataWithSourceStopped.php:186 and transfer_volumes.go:310 start the whole stack.
    clone = _mv_clone(bench, route)
    _copied_volume(bench, clone, "/probe", _mv_volume_at(web, "/probe"), "marker", marker)
    bench.step = "Check that only the previously running part resumed after the copy"
    resumed = running(bench, web_name, previous=web["Id"])
    check(_mv_get_file(resumed) == marker, "The original web volume lost its file during the copy")
    wait(lambda: not bench.api("GET", route)["status"].startswith("starting"),
         "the source start to finish", 15)
    after = _state(bench, route, web_name)
    check("resource.docker_compose_raw" not in _changed(before, after), "Cloning changed the original Compose file")
    current = inspect(worker_name)
    check(not current or not current["State"]["Running"],
          "Copying the web volume restarted a worker the user had stopped. Docker.State.Running")


def _redis(container, *args):
    return _mv_command("exec", container, "redis-cli", "--raw", *args)


def test_PRCR_15(bench):
    """Include the latest writes when a running Redis is excluded from the service status."""
    route, (web, cache) = service(bench, f"""services:
  web:
    image: {NGINX}
  cache:
    image: {REDIS}
    volumes:
      - cache-data:/data
volumes:
  cache-data: {{}}
""", "web", "cache")
    cache_name = cache["Name"].lstrip("/")
    part = _part(bench, route, "cache", "databases")
    _status(bench, route, "running")
    bench.step = "Exclude the cache from status and stop only the web part"
    bench.api("PATCH", part, 200, {"exclude_from_status": True})
    _stop(bench, _part(bench, route, "web"), web["Name"].lstrip("/"))
    _status(bench, route, "exited")
    bench.step = "Save a control key and then write a second key before copying"
    first, last = name(), name()
    check(len(_redis(cache_name, "CONFIG", "GET", "save").splitlines()) == 2, "Redis snapshots are disabled")
    check(_redis(cache_name, "SET", "control", first) == "OK" and _redis(cache_name, "SAVE") == "OK",
          "Redis did not save the control key")
    check(_redis(cache_name, "SET", "recent", last) == "OK" and _redis(cache_name, "GET", "recent") == last,
          "The running Redis did not accept the second key")
    before = _state(bench, route, cache_name)
    # Service.php:484-491 and transfer_volumes.go:202-206 omit the running cache from the decision
    # to stop before copying. A normal Redis shutdown writes the pending changes to disk.
    clone = _mv_clone(bench, route)
    target = _copied_volume(bench, clone, "/data", _mv_volume_at(cache, "/data"), "dump.rdb")
    bench.api("POST", clone + "/start", 200, {})
    copied = running(bench, "cache-" + clone.split("/")[1])
    _mv_separate_volumes(cache, copied, "/data")
    check(_mv_volume_at(copied, "/data") == target, "The cloned cache mounted a different volume")
    bench.step = "Compare the saved key and the latest write on both instances"
    wait(lambda: _redis(copied["Id"], "PING") == "PONG", "the cloned Redis to answer", 10)
    check(_redis(copied["Id"], "GET", "control") == first, "The copy is missing the control snapshot")
    after = _state(bench, route, cache_name)
    check(_redis(cache_name, "GET", "recent") == last, "The original cache lost its latest write")
    restarted = "Docker[0].State.StartedAt" in _changed(before, after)
    check(_redis(copied["Id"], "GET", "recent") == last,
          "The copy contains the old snapshot and lost the latest write. "
          + ("The cache restarted." if restarted else "The cache kept running during the copy."))


def _stop_stack(bench, route, container):
    _status(bench, route, "running")
    bench.step = "Stop the service and wait for Docker to remove its container"
    bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
    wait(lambda: inspect(container) is None, "the service container to be removed", 25)
    _status(bench, route, "exited")


def _has_volume(volume):
    return volume in _mv_command("volume", "ls", "-q").splitlines()


def test_PRCR_16(bench):
    """Keep a deleted service and its volume gone when a Compose build finishes."""
    compose = f"""services:
  web:
    build:
      context: .
      dockerfile_inline: |
        FROM {NGINX}
    volumes:
      - uploads:/probe
volumes:
  uploads: {{}}
"""
    route, [web] = service(bench, compose, "web")
    container = web["Name"].lstrip("/")
    volume = _mv_volume_at(web, "/probe")
    marker = name()
    _mv_put_file(web, marker)
    check(volume and _mv_get_file(web) == marker, "The first build did not mount the control volume")
    _stop_stack(bench, route, container)
    # Give the delete job time to finish during an ordinary build step. The unique label
    # keeps Docker from reusing a cached step. Activity output stays in memory.
    build = f"FROM {NGINX}\n        LABEL revision={marker}\n        RUN sleep 1 && echo building-site && sleep 21"
    _edit(bench, route, compose.replace("FROM " + NGINX, build))
    before = _state(bench, route)
    check(volume in before["persistent_storages"]["name"].values(), "The edit removed the control volume")
    config = "/data/coolify/" + route + "/docker-compose.yml"
    network = route.split("/")[1]

    def network_exists():
        return network in _mv_command("network", "ls", "--format", "{{.Name}}").splitlines()

    check(_file_exists(config) and network_exists(), "The control configuration or network is missing")
    bench.step = "Wait until the next start has reached the build step"
    activity = bench.api("POST", route + "/start", 200, {})["activity_id"]

    def building():
        row = bench.api("GET", f"{route}/activities/{activity}")
        check(row["status"] in ("queued", "in_progress"), "The build finished before the delete check")
        return "building-site" in (row.get("output") or "")

    wait(building, "the build step in the service activity", 28)
    check(_has_volume(volume) and inspect(container) is None,
          "The control volume or build state changed before deletion")
    # StopService.php:24-33 and stopping.go:259-264 mark the activity cancelled.
    # RunRemoteProcess.php:117-126 and activity/run.go:71 wait for the Docker command.
    bench.step = "Delete the building service and its volume but keep the configuration and network"
    reply = bench.http.delete(route + "?delete_volumes=true&delete_connected_networks=false"
                              "&delete_configurations=false&docker_cleanup=false")
    if reply.status_code in (409, 422):
        check(bench.http.get(route).status_code == 200 and _has_volume(volume),
              "The refused deletion removed the service or its volume")
        return
    check(reply.status_code == 200, "The service delete request did not complete")
    wait(lambda: bench.http.get(route).status_code == 404 and not _has_volume(volume),
         "the service record and original volume to disappear during the build", 20)
    check(_file_exists(config) and network_exists(), "Deletion removed the retained configuration or network")
    bench.step = "Watch for a new container or volume after the build step ends"
    end = time.monotonic() + 35
    while time.monotonic() < end:
        current = inspect(container)
        if current and current["State"]["Running"]:
            check(bench.http.get(route).status_code == 404, "The deleted service returned in Coolify")
            check(current["Config"]["Labels"].get("revision") == marker,
                  "An unexpected build started after service deletion")
            check(False, "The deleted service started again without a Coolify record. Docker.State.Running")
        time.sleep(1)
    check(not inspect(container) and not _has_volume(volume),
          "The build recreated a container or volume after the service was deleted")


def _start_result(bench, route):
    activity = bench.api("POST", route + "/start", 200, {})["activity_id"]

    def finished():
        row = bench.api("GET", f"{route}/activities/{activity}")
        return row if row["status"] not in ("queued", "in_progress") else None

    return wait(finished, "the service start result", 30)


def _default_destination(bench):
    where = _location(bench)
    destinations = bench.api("GET", f"servers/{bench.server}/destinations")
    where["destination_uuid"] = next(item["uuid"] for item in destinations if item["network"] == "coolify")
    return where


def test_PRCR_17(bench):
    """Keep a stopped service deployable when deleting a destination it uses as an external network."""
    network = name()
    where = _default_destination(bench)
    compose = f"""services:
  web:
    image: {NGINX}
    networks:
      - {network}
networks:
  {network}:
    external: true
"""
    bench.step = "Create the shared network as an additional Docker destination on the same host"
    destinations = f"servers/{bench.server}/destinations"
    item = bench.api("POST", destinations, 201, {"network": network, "name": name()})
    destination = "destinations/" + item["uuid"]

    def exists():
        return network in _mv_command("network", "ls", "--format", "{{.Name}}").splitlines()

    wait(exists, "the new destination network", 15)
    bench.step = "Confirm the web container uses the destination network through Compose"
    uid = bench.api("POST", "services", 201, where | dict(
        docker_compose_raw=encoded(compose), instant_deploy=False))["uuid"]
    route = "services/" + uid
    container = "web-" + uid
    check(_start_result(bench, route)["status"] == "finished", "The first service start failed")
    initial = _state(bench, route, container)
    check(network in initial["Docker[0].NetworkSettings"]["Networks"], "The external network was not in use")
    _stop_stack(bench, route, container)
    before = _state(bench, route)
    check(exists() and network in before["resource"]["docker_compose_raw"],
          "The stop removed the network or its Compose reference")

    # StandaloneDocker.php:184-186 and destinations/destinations.go:18-25 look at the
    # assigned destination. Service.php:1904-1920 also knows about external networks.
    bench.step = "Delete the destination while its Compose consumer is stopped"
    reply = bench.http.delete(destination)
    check(reply.status_code in (200, 409, 422), "Unexpected destination deletion response")
    removed = not exists()
    after = _state(bench, route)
    check("resource.docker_compose_raw" not in _changed(before, after),
          "Deleting the destination rewrote another service's Compose file")
    bench.step = "Start the unchanged service again and check the external network"
    result = _start_result(bench, route)
    if removed and result["status"] != "finished":
        message = (result.get("output") or "").lower()
        check("network" in message and ("external" in message or "not found" in message),
              "The second start failed without a clear network error")
        check(False, "Deleting a destination removed a stopped service's external network. The service cannot start")
    check(result["status"] == "finished", "The service could not restart after destination deletion")
    final = _state(bench, route, container)
    check(network in final["Docker[0].NetworkSettings"]["Networks"], "The service lost its external network")


def test_PRCR_18(bench):
    """Finish deleting a database's files when the user immediately deletes its empty project."""
    title = name()

    def create():
        where = _default_destination(bench)
        bench.step = "Start a Redis database with the same display name in a separate project"
        uid = bench.api("POST", "databases/redis", 201, where | dict(
            name=title, image=REDIS, instant_deploy=False))["uuid"]
        route = "databases/" + uid
        bench.api("POST", route + "/start", 200, {})
        container = running(bench, uid)
        volume = _mv_volume_at(container, "/data")
        config = "/data/coolify/" + route + "/docker-compose.yml"
        check(volume and _has_volume(volume) and _file_exists(config), "Missing control volume or configuration")
        return "projects/" + where["project_uuid"], route, uid, volume, config

    control, first, one, old_volume, old_file = create()
    project, second, two, volume, config = create()
    check(old_volume != volume and first != second, "The two databases need independent storage")
    before = _state(bench, second, two)
    options = "?delete_volumes=true&delete_configurations=true&docker_cleanup=false"
    bench.step = "Check that normal database deletion cleans only its own files"
    bench.api("DELETE", first + options)
    wait(lambda: not inspect(one) and not _has_volume(old_volume) and not _file_exists(old_file),
         "the control database, its volume and its configuration to be removed", 25)
    bench.api("DELETE", control)
    after = _state(bench, second, two)
    check(not _changed(before, after).intersection({"Docker[0].Id", "Docker[0].State.StartedAt",
                                                   "persistent_storages.name", "file_storages.fs_path"})
          and _has_volume(volume) and _file_exists(config), "Deleting one database changed the other database")

    # ProjectController.php:475-479 sees the project as empty before DeleteResourceJob runs.
    # StopDatabase.php:68 reads the removed environment. stopping.go:114-117 tolerates a missing team.
    bench.step = "Delete the other database and its project without waiting for the cleanup job"
    bench.api("DELETE", second + options)
    reply = bench.http.delete(project)
    check(reply.status_code in (200, 400, 409), "Unexpected project deletion response")
    wait(lambda: not inspect(two), "the second database container to be removed", 30)
    if reply.status_code == 200:
        check(bench.http.get(project).status_code == 404, "The project did not disappear")
    bench.step = "Check the selected volume and configuration after the container is gone"
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline and (_has_volume(volume) or _file_exists(config)):
        time.sleep(1)
    left = [kind for kind, exists in (("volume", _has_volume(volume)), ("configuration", _file_exists(config)))
            if exists]
    check(not left, "Database cleanup left these objects on the server after project deletion. " + ", ".join(left))
