"""Check what group actions do to other applications, previews and stored files."""

import signal

import pytest

from ..bench import CheckFailed, check, name, wait
from ..running import inspect, running, service
from .test_copies import _mv_clone, _mv_command, _mv_get_file, _mv_put_file, _mv_volume_at
from .test_mounts import _mount, _update
from .test_queue import _held, _one_build
from .test_running_parts import _restart, _status
from .test_running_releases import completed, deploy_release, deployment_states, live_release, release_ids
from .test_service_edits import _edit
from .test_status import NGINX, _app, _app_containers, _location, _uuid


@pytest.fixture(autouse=True)
def _case_budget():
    def expired(signum, frame):
        raise CheckFailed("The group action did not finish in time")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(90)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def test_PRCR_19(bench):
    """Report which application started when a tag deployment fills the queue."""
    where, tag = _location(bench), name()
    apps = [_app(bench, where, name=name()) for _ in range(2)]
    for route in apps:
        bench.step = "Tag two idle applications and check their empty histories"
        added = bench.http.post(route + "/tags", json={"tag_name": tag})
        check(added.status_code in (200, 201), "Could not add the shared tag")
        check(not deployment_states(bench, _uuid(route)) and not _app_containers(route),
              "An application was already deployed")

    server = "servers/" + bench.server
    limit = bench.api("GET", server)["settings"]["deployment_queue_limit"]
    try:
        with _one_build(bench) as started:
            bench.api("PATCH", server, 201, {"deployment_queue_limit": 1})
            _held(bench, started, seconds=16)
            bench.step = "Deploy both applications with one place left in the queue"
            reply = bench.http.post("deploy", json={"tag": tag})
            check(reply.status_code in (200, 207, 429), "The tag deployment request failed")
            if reply.status_code == 429:
                check("queue is full" in reply.text.lower(), "The request hit a different limit")

            accepted = [(route, job) for route in apps for job in deployment_states(bench, _uuid(route))]
            started.extend(job for _, job in accepted)
            if not accepted:
                check(reply.status_code == 429, "The tag deployment started neither application")
                return
            for route, job in accepted:
                completed(bench, job)
                live_release(bench, _uuid(route))
            for route in apps:
                if not any(target == route for target, _ in accepted):
                    check(not _app_containers(route), "The other application started without a deployment")
            bench.step = "Compare the tag response with the applications that started"
            check(all(job in reply.text or _uuid(route) in reply.text for route, job in accepted),
                  "The tag response omitted an application that started despite the full queue")
    finally:
        bench.api("PATCH", server, 201, {"deployment_queue_limit": limit})


def _preview(bench, route, number, marker):
    bench.step = "Start a preview and write its own file"
    result = bench.api("POST", route + "/previews", 201, dict(
        pull_request_id=number, docker_tag=NGINX.split(":")[1], instant_deploy=True))
    completed(bench, result["deployment_uuid"])
    container = live_release(bench, _uuid(route), number)
    _mv_put_file(container, marker)
    check(_mv_get_file(container) == marker, "The preview did not save its file")
    return container


def test_PRCR_20(bench):
    """Remove the volume actually used by a preview after the application volume was renamed."""
    route = _app(bench, _location(bench))
    storages = route + "/storages"
    uploads = bench.api("POST", storages, 201, dict(type="persistent", name="uploads", mount_path="/probe"))
    bench.api("POST", storages, 201, dict(type="persistent", name="cache", mount_path="/cache"))
    old, new = name(), name()
    first = _preview(bench, route, 1, old)
    bench.step = "Rename the volume before opening a second preview"
    bench.api("PATCH", storages, 200, dict(type="persistent", uuid=uploads["uuid"], name=name()))
    second = _preview(bench, route, 2, new)
    original = _mv_volume_at(first, "/probe")
    control = _mv_volume_at(first, "/cache")
    volumes = [_mv_volume_at(row, path) for row in (first, second) for path in ("/probe", "/cache")]
    check(all(volumes) and len(set(volumes)) == 4 and _mv_get_file(first) == old,
          "The previews did not have separate volumes and files")

    bench.step = "Delete only the older preview and wait for its unchanged volume to disappear"
    bench.api("DELETE", route + "/previews/1")
    wait(lambda: not release_ids(_uuid(route), 1, all_states=True)
         and control not in _mv_command("volume", "ls", "-q").splitlines(), "preview cleanup", 30)
    bench.api("GET", route + "/previews/1", 404)
    current = live_release(bench, _uuid(route), 2)
    check(current["Id"] == second["Id"] and _mv_get_file(current) == new,
          "Deleting the first preview disturbed the other preview or its files")
    if original in _mv_command("volume", "ls", "-q").splitlines():
        saved = _mv_command("run", "--rm", "--mount", f"type=volume,source={original},target=/read,readonly",
                            "--entrypoint", "sh", NGINX, "-c", "if test -f /read/marker; then cat /read/marker; fi")
        if saved == old:
            raise CheckFailed("The deleted preview left its old uploads volume and files on the server")
        raise CheckFailed("The deleted preview left its old uploads volume on the server")


def test_PRCR_21(bench):
    """Keep a moved configuration file when its old path gets a new file."""
    route = _app(bench, _location(bench))
    app = _uuid(route)
    path, moved = "/config/current.txt", "/config/previous.txt"
    old, new = name(), name()
    storage = _mount(bench, app, path, content=old)
    _update(bench, app, storage, mount_path=moved)
    before = deploy_release(bench, app)
    bench.step = "Check the moved file before reusing the free path"
    check(_mv_command("exec", before["Id"], "cat", moved) == old
          and not any(row["Destination"] == path for row in before["Mounts"]),
          "The first deployment did not move the file")

    _mount(bench, app, path, content=new)
    rows = bench.api("GET", route + "/storages")["file_storages"]
    saved = {row["mount_path"]: row.get("content") for row in rows}
    check(saved.get(path) == new and saved.get(moved) == old,
          "Adding a replacement file lost one of the saved configurations")
    after = deploy_release(bench, app, previous=before["Id"])
    bench.step = "Compare the two saved files with both files in the new container"
    mounts = {row["Destination"] for row in after["Mounts"]}
    check(path in mounts and moved in mounts, "The redeployment dropped a file mount")
    actual = {target: _mv_command("exec", after["Id"], "cat", target) for target in (path, moved)}
    check(actual[moved] == old, "The new file overwrote the configuration moved to another path")
    check(actual[path] == new, "The moved configuration overwrote the new file at the original path")


def test_PRCR_22(bench):
    """Copy only the current uploads after a service switches to a fresh volume."""
    def compose(volume):
        return f"""services:
  web:
    image: {NGINX}
    volumes:
      - {volume}:/probe
volumes:
  {volume}: {{}}
"""

    def retired(row):
        return _mv_command("exec", row["Id"], "sh", "-ec",
                           "if test -f /probe/retired; then cat /probe/retired; fi")

    route, [first] = service(bench, compose("uploads"), "web")
    old, new = name(), name()
    _mv_put_file(first, old)
    _mv_command("exec", first["Id"], "mv", "/probe/marker", "/probe/retired")
    check(retired(first) == old, "The original volume did not save its file")

    _edit(bench, route, compose("fresh"))
    [current] = _restart(bench, route, first)
    volumes = {_mv_volume_at(row, "/probe") for row in (first, current)}
    check(None not in volumes and len(volumes) == 2, "The service did not switch volumes")
    _mv_put_file(current, new)
    check(_mv_get_file(current) == new and not retired(current),
          "The new volume did not start with only its own file")
    _status(bench, route, "running")
    clone = _mv_clone(bench, route)

    # The source restarts only after the chain of volume copies has ended.
    resumed = running(bench, current["Name"].lstrip("/"), previous=current["Id"])
    check(_mv_get_file(resumed) == new and not retired(resumed),
          "Cloning changed the source service's current files")
    bench.step = "Read the active files from the independent volume of the clone"
    bench.api("POST", clone + "/start", 200, {})
    copy = running(bench, "web-" + _uuid(clone))
    target = _mv_volume_at(copy, "/probe")
    check(target and target not in volumes, "The clone lacks an independent volume")
    check(_mv_get_file(copy) == new, "The clone lost the current uploads")
    check(retired(copy) != old, "The clone mixed files from a retired volume into the current uploads")


def test_PRCR_23(bench):
    """Clone the latest shared configuration after removing the worker that saved it."""
    def part(label):
        return f"""  {label}:
    image: {NGINX}
    volumes:
      - type: bind
        source: ./settings.txt
        target: /{label}.txt
"""

    def read(container, part_name):
        return _mv_command("exec", container["Id"], "cat", "/" + part_name + ".txt")

    old, new = name(), name()
    initial = f"        content: '{old}'\n"
    web_only = "services:\n" + part("web")
    route, (web, worker) = service(bench, web_only + initial + part("worker") + initial, "web", "worker")
    check(read(web, "web") == read(worker, "worker") == old,
          "The two parts did not start with the same configuration")
    bench.step = "Edit the shared file through the worker storage and check both containers"
    storages = route + "/storages"
    rows = bench.api("GET", storages)["file_storages"]
    target = [row for row in rows if row["mount_path"] == "/worker.txt"]
    check(len(target) == 1, "The worker file mount is missing")
    bench.api("PATCH", storages, 200, dict(type="file", uuid=target[0]["uuid"], content=new))
    wait(lambda: read(web, "web") == read(worker, "worker") == new, "both parts to read the edit", 15)

    _status(bench, route, "running")
    _edit(bench, route, web_only)
    [current] = _restart(bench, route, web, settled=False)
    wait(lambda: not inspect(worker["Id"]), "removal of the worker container", 15)
    check(read(current, "web") == new, "Removing the worker rolled back the shared configuration")

    clone = _mv_clone(bench, route)
    bench.step = "Compare the remaining part and its clone after the worker was removed"
    bench.api("POST", clone + "/start", 200, {})
    copy = running(bench, "web-" + _uuid(clone))
    check(read(current, "web") == new, "Cloning rolled back the original service's shared file")
    copied = read(copy, "web")
    check(copied != old, "The clone restored the old shared file and lost the worker's saved edit")
    check(copied == new, "The clone lost the shared configuration of the remaining part")
