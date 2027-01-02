"""Compare saved storage settings with the files a later action actually uses."""

import os
import re
import signal
from time import sleep

import pytest

from ..bench import CheckFailed, check, name, wait
from ..deployment import encoded
from ..running import proxy, running, service
from .test_copies import _mv_command, _mv_put_file, _mv_volume_at
from .test_page_forms import shown, visit
from .test_running_backups import _file_exists
from .test_running_parts import _domain as _hostname, _http, _restart, _status
from .test_service_edits import _domain, _edit, _part, _stopped
from .test_status import NGINX, _location, _uuid
from .test_volume_restore import _archive, _data, _execution, _history, _members, _start


@pytest.fixture(autouse=True)
def _case_budget():
    def expired(signum, frame):
        raise CheckFailed("The storage check did not finish in time")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(90)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _mount_source(container, path):
    matches = [row["Source"] for row in container["Mounts"] if row["Destination"] == path]
    check(len(matches) == 1, "The expected mount is missing or ambiguous")
    return matches[0]


def _file_row(bench, route, path):
    rows = bench.api("GET", route + "/storages")["file_storages"]
    active = [row for row in rows if row["mount_path"] == path and not row.get("is_detached_from_compose")]
    check(len(active) == 1, "The active file storage is missing or ambiguous")
    return active[0]


def test_PRCR_24(bench):
    """Keep the latest configuration when a service file moves back to its first host path."""
    def compose(source):
        return f"""services:
  web:
    image: {NGINX}
    volumes:
      - type: bind
        source: ./{source}
        target: /settings.txt
"""

    def read(row):
        return _mv_command("exec", row["Id"], "cat", "/settings.txt")

    old, new = name(), name()
    original = compose("settings.txt")
    route, [first] = service(bench, original + f"        content: '{old}'\n", "web")
    start = _mount_source(first, "/settings.txt")
    check(read(first) == old, "The original settings file is missing")
    _edit(bench, route, compose("current.txt"))
    [moved] = _restart(bench, route, first)
    check(_mount_source(moved, "/settings.txt") != start and read(moved) == old,
          "The first move did not carry the configuration to the new host path")

    bench.step = "Save the edited file and check it inside the running container"
    record = _file_row(bench, route, "/settings.txt")
    bench.api("PATCH", route + "/storages", 200, dict(type="file", uuid=record["uuid"], content=new))
    wait(lambda: read(moved) == new, "the edited configuration in the container", 15)
    _edit(bench, route, original)
    [back] = _restart(bench, route, moved)
    bench.step = "Compare the active file with the saved configuration after moving back"
    check(_mount_source(back, "/settings.txt") == start, "The service did not return to its first host path")
    saved = _file_row(bench, route, "/settings.txt")
    check(saved.get("content") == new, "Moving the file back discarded the saved edit")
    check(read(back) == new, "Coolify shows the edited configuration but the service runs with the old file")


def test_PRCR_25(bench):
    """Keep the domain when the only service container is renamed back to its first name."""
    def compose(part):
        return f"services:\n  {part}:\n    image: {NGINX}\n"

    def published(part):
        row = running(bench, part + "-" + _uuid(route))
        marker = name()
        _mv_command("exec", row["Id"], "sh", "-ec",
                    'printf %s "$1" > /usr/share/nginx/html/index.html', "write", marker)
        check(_mv_command("exec", row["Id"], "wget", "-qO-", "http://127.0.0.1/") == marker,
              "The web container did not serve its own page")

        def routed():
            reply = _http(hostname)
            return reply is not None and reply.status_code == 200 and reply.text == marker

        return routed

    proxy(bench)
    hostname = _hostname()
    url = "http://" + hostname
    route = _stopped(bench, compose("web"))
    _domain(bench, route, "web", url)
    _edit(bench, route, compose("site"))
    site = _part(bench, route, "site")
    check(bench.api("GET", site).get("fqdn") == url, "The first rename did not move the domain")
    bench.api("POST", route + "/start", 200, {})
    wait(published("site"), "the first renamed container through the domain", 20)
    _status(bench, route, "running")

    _edit(bench, route, compose("web"))
    bench.api("POST", route + "/restart", 200, {})
    routed = published("web")
    bench.step = "Check the active container and the removed name after undoing the rename"
    current = bench.api("GET", _part(bench, route, "web"))
    former = bench.api("GET", site)
    owners = [part["name"] for part in (current, former) if part.get("fqdn") == url]
    check(owners, "Undoing the rename removed the domain from both names")
    sleep(8)  # For a moment, the proxy can still use the address of the removed container.
    check(routed(), f"The domain belongs to {owners} and does not serve the running container web")
    check(owners == ["web"], f"The domain belongs to {owners}, not to the running container web")


def _delete_worker(bench, page, where, route):
    path = f"/project/{where['project_uuid']}/environment/{where['environment_uuid']}/service/{_uuid(route)}"
    visit(bench, page, path)
    bench.step = "Open the removed worker's settings and delete only that container"
    table = page.get_by_role("link", name="Open Worker settings", exact=True)
    card = page.locator("div.group").filter(has=page.get_by_text("Worker", exact=True))
    grid = card.get_by_role("button", name="Resource settings", exact=True)
    shown(table.or_(grid).filter(visible=True), "the worker settings").click()
    actions = page.locator("[data-service-resource-actions]")
    shown(actions.get_by_role("button", name="Delete", exact=True).filter(visible=True),
          "the worker delete button").click()
    dialog = shown(page.get_by_role("dialog", name=re.compile("Service Application Deletion", re.I)),
                   "the container deletion dialog")
    if re.search(r"backup|archive", dialog.inner_text(), re.I):
        return False
    fields = dialog.locator('input[type="text"]:not([readonly])').filter(visible=True)
    advance = dialog.get_by_role("button", name="Continue", exact=True).filter(visible=True)
    if not fields.count() and advance.count():
        advance.first.click()
    shown(fields, "the worker name field").fill("Worker")
    final = dialog.get_by_role("button", name=re.compile("^(Confirm|Permanently Delete|Delete)$", re.I))
    button = shown(advance.or_(final).filter(visible=True), "the worker deletion confirmation")
    password = button.inner_text().strip() == "Continue"
    button.click()
    if password:
        shown(dialog.locator('input[type="password"]'), "the password field").fill(os.environ["BENCH_PASSWORD"])
        shown(final.filter(visible=True), "the final confirmation").click()
    return True


def test_PRCR_26(bench, page):
    """Keep the backup history of a shared volume when a removed worker is deleted."""
    where = _location(bench)
    web = f"""services:
  web:
    image: {NGINX}
    volumes:
      - uploads:/files
"""
    worker = f"""  worker:
    image: {NGINX}
    volumes:
      - uploads:/probe
"""
    volumes = "volumes:\n  uploads: {}\n"
    data = where | dict(docker_compose_raw=encoded(web + worker + volumes), instant_deploy=False)
    route = "services/" + bench.api("POST", "services", 201, data)["uuid"]
    bench.api("POST", route + "/start", 200, {})
    writer = running(bench, "worker-" + _uuid(route))
    reader = running(bench, "web-" + _uuid(route))
    volume = _mv_volume_at(writer, "/probe")
    check(volume and _mv_volume_at(reader, "/files") == volume, "The two parts must share one volume")
    marker = name()
    _mv_put_file(writer, marker)
    part = _part(bench, route, "worker")
    rows = bench.api("GET", route + "/storages")["persistent_storages"]
    owner = [row for row in rows if row["mount_path"] == "/probe" and row["name"] == volume]
    check(len(owner) == 1, "The worker's volume is missing")
    path = route + "/storages/" + owner[0]["uuid"] + "/backups"
    bench.api("PUT", path, 201, dict(frequency="0 0 1 1 *", enabled=True, save_s3=False))
    archive = _execution(bench, path, _start(bench, path))
    with _archive(archive) as saved:
        files = _members(saved)
        check("marker" in files and _data(saved, files["marker"]) == marker.encode(),
              "The control archive did not contain the shared file")

    _status(bench, route, "running")
    _edit(bench, route, web + volumes)
    [current] = _restart(bench, route, reader, settled=False)
    check(_mv_volume_at(current, "/files") == volume and bench.api("GET", path)["enabled"]
          and any(row["uuid"] == archive["uuid"] for row in _history(bench, path)),
          "Removing the worker from Compose already lost the shared volume or its backup history")
    if not _delete_worker(bench, page, where, route):
        return
    wait(lambda: bench.http.get(part).status_code == 404, "the worker record to disappear", 15)
    bench.step = "Find the saved archive through the surviving service storage"
    check(_mv_command("exec", current["Id"], "cat", "/files/marker") == marker,
          "Deleting the worker removed the shared uploads")
    rows = bench.api("GET", route + "/storages")["persistent_storages"]
    for row in rows:
        if row["name"] != volume:
            continue
        schedule = route + "/storages/" + row["uuid"] + "/backups"
        result = bench.http.get(schedule)
        check(result.status_code in (200, 404), "The volume schedule lookup failed")
        if result.status_code == 200 and result.json()["enabled"]:
            if any(item["uuid"] == archive["uuid"] for item in _history(bench, schedule)):
                return
    check(_file_exists(archive["filename"]), "Deleting the worker erased a shared volume backup without warning")
    raise CheckFailed("The shared uploads still work but their backup schedule and archive are no longer accessible")
