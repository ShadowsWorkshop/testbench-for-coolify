"""Check user files after changes to an application or service."""

import json
import os
import re

from ..bench import check, docker, name, wait
from ..deployment import queue
from ..running import host, inspect, running, service
from .test_compose_apps import COMPOSE, Repository, part, register, run_in, web
from .test_compose_apps import git_http  # noqa: F401
from .test_config_resources import _apply, _document, _export, _link, _plan, _project, _send, _status
from .test_copies import _mounted
from .test_page_forms import shown, visit
from .test_previews import _volume_exists
from .test_running_backups import _file_exists, _host_output
from .test_running_compose import volume_at
from .test_running_parts import _restart
from .test_second_server import (_destination, _finish, _inside, _local_clone, _local_service,
                                 _one, _read_file, _remote_container, _volume_files)
from .test_second_server import remote, second_server  # noqa: F401
from .test_service_edits import _edit, _rows
from .test_status import NGINX, _status as _resource_status
from .test_switches import dockerfile, save


def _deployment_hint(logs):
    """Return only fixed labels, even if a log line contains a repository address."""
    if isinstance(logs, str):
        try:
            logs = json.loads(logs)
        except ValueError:
            return "no structured log"
    if isinstance(logs, dict):
        logs = list(logs.values())
    if not isinstance(logs, list):
        return "no log"
    errors = (
        ("does not support shallow", "shallow clone unsupported"),
        ("could not resolve", "host lookup failed"),
        ("failed to connect", "connection failed"),
        ("repository not found", "repository missing"),
        ("could not read username", "Git login requested"),
        ("could not read from remote", "Git read failed"),
        ("not a git repository", "invalid Git repository"),
        ("unable to access", "Git access failed"),
        ("permission denied", "permission denied"),
        ("no such file", "missing file"),
        ("no configuration file", "missing Compose file"),
        ("no service selected", "no Compose service"),
        ("undefined network", "undefined network"),
        ("invalid mount", "invalid mount"),
        ("pull access denied", "image pull refused"),
        ("timeout", "timeout"),
    )
    # Cleanup and separators often follow the actual error. Keep both categories.
    endings = (("gracefully shutting down", "helper shutdown"), ("====", "separator"),
               ("deployment failed", "deployment failed"), ("pulling", "image pull"),
               ("starting deployment", "deployment start"))
    last = reason = None
    for row in logs:
        if not isinstance(row, dict) or row.get("hidden") or row.get("sensitive"):
            continue
        for line in str(row.get("output") or "").lower().splitlines():
            if line.strip():
                error = next((label for phrase, label in errors if phrase in line), None)
                reason = error or reason
                last = error or next((label for phrase, label in endings if phrase in line), "other")
    return f"last visible line = {last or 'none'}, error = {reason or 'unclassified'}"


# ApplicationAdapter.php:628 and Application.php:763-774 remove the configuration tree.
# Go projectconfig/apply.go:533-535 and jobs/misc/delete_resource.go:266-275 do the same.
def test_PRSS_94(bench, git_http, tmp_path):
    """Keep uploaded files when removing a Compose application from coolify.json without deleting its data."""
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: "services:\n" + web("    volumes:\n      - ./uploads:/uploads\n")})
    # Creating through coolify.json selects the default GitHub source for a plain repository.
    # Use the same public Git settings as register() and keep the project for the import.
    server = host(bench)
    project, environment = _project(bench)
    bench.step = "Register the runner Git repository as a public Compose application"
    app = bench.api("POST", "applications/public", 201, dict(
        project_uuid=project, environment_uuid=environment, server_uuid=server,
        git_repository=repo.url, git_branch="main", build_pack="dockercompose",
        docker_compose_location="/" + COMPOSE, is_git_shallow_clone_enabled=False,
        instant_deploy=False, is_auto_deploy_enabled=False, autogenerate_domain=False, name=name(),
    ))["uuid"]
    route = "applications/" + app
    job = queue(bench, app)
    bench.step = "Wait for the first deployment of the Git Compose application"

    def deployed():
        row = bench.api("GET", "deployments/" + job)
        if row["status"] in ("queued", "pending", "in_progress"):
            return False
        if row["status"] != "finished":
            check(False, "The first Compose deployment failed. " + _deployment_hint(row.get("logs")))
        return True

    wait(deployed, "the initial deployment", 100)
    link = _link(bench, project)
    document = _export(bench, environment, 1)
    plan = _plan(bench, environment, document)
    check(not plan["errors"] and [change["kind"] for change in plan["changes"]] == ["import"],
          "The export did not plan just the import of the running application")
    _apply(bench, link, document)
    current = part(bench, app)
    root = "/data/coolify/" + route
    folder = root + "/uploads"
    config = root + "/" + COMPOSE
    check(_file_exists(config), "The generated Compose file is missing before removal")
    check(any(m["Type"] == "bind" and m["Source"] == folder and m["Destination"] == "/uploads"
              for m in current["Mounts"]), "Docker did not mount the relative uploads directory")
    bench.step = "Save a file through the application and verify it on the server"
    path = folder + "/marker"
    marker = name()
    run_in(current, "sh", "-ec", 'printf %s "$1" > /uploads/marker', "write", marker)
    check(_host_output("cat", path) == marker.encode(), "The application did not save the marker")

    revision = _send(bench, link, _document({}))
    bench.step = "Approve removal with Also delete its data unchecked"
    check(_status(bench, link, revision) == "waiting_approval", "Coolify did not ask for removal approval")
    bench.api("POST", f"config/revisions/{revision}/approve", 200, {"delete_data": []})
    wait(lambda: bench.http.get(route).status_code == 404 and not inspect(current["Id"])
         and not _file_exists(config), "the application, container and generated Compose file to go", 75)
    bench.step = "Read the upload after configuration cleanup"
    check(_file_exists(path) and _host_output("cat", path) == marker.encode(),
          "The uploaded file was lost although deletion of data was off")


def _save_markers(bench, source):
    bench.step = "Write the same marker to the uploads folder and a named volume"
    marker = name()
    run_in(source, "sh", "-ec", 'echo "$1" > /uploads/marker && echo "$1" > /records/marker', "write", marker)
    for path in ("/uploads/marker", "/records/marker"):
        check(_read_file(docker, source["Id"], path) == marker, "The original did not save both markers")
    return marker


# The clone page includes "Stored files" in "What is copied" when Clone volume data is on.
# helpers/services.php:775-798 and cloneresource/service.go:97-123,148-167 copy directory
# settings. Only the named volume gets a data copy. Use that copy as a control.
def test_PRSS_95(bench, remote):
    """Compare stored uploads and named volume data after cloning a service to the second server."""
    route, [source] = service(bench, f"""services:
  web:
    image: {NGINX}
    volumes:
      - ./uploads:/uploads
      - records:/records
volumes:
  records: {{}}
""", "web")
    original = "web-" + route.split("/")[1]
    _resource_status(bench, route, "running", 55)
    marker = _save_markers(bench, source)

    bench.step = "Clone the running service with Clone volume data selected"
    data = dict(destination_uuid=_destination(bench, remote), name=name(), clone_volumes=True)
    copy = bench.api("POST", route + "/clone", 201, data)["uuid"]
    check("services/" + copy != route, "Coolify returned the original service")
    [volume] = _mounted(bench, "services/" + copy, "/records")
    wait(lambda: "marker" in (_volume_files(_inside, volume["name"], "service") or set()),
         "the named volume marker on the second server", 60)
    running(bench, original)
    bench.api("POST", f"services/{copy}/start", 200, {})
    clone = _remote_container(bench, "web-" + copy)
    bench.step = "Check that the original still has its files after the copy"
    for path in ("/uploads/marker", "/records/marker"):
        check(_read_file(docker, original, path) == marker, "The original service lost a marker during cloning")

    bench.step = "Compare both files from inside the clone"
    check(_read_file(_inside, clone, "/records/marker") == marker, "The named volume copy did not match")
    check(_read_file(_inside, clone, "/uploads/marker") == marker,
          "The clone has the named volume marker but lacks the uploaded file from the relative folder")


# ApplicationDeploymentJob.php:6090,6275-6285 and deploy/compose_file.go:327-335
# include every file storage, even a directory marked "Not in Compose".
def test_PRSS_96(bench, git_http, tmp_path):
    """Keep active storage and leave a retired page folder detached when switching to Dockerfile."""
    old_page, new_page = name(), name()
    repo = Repository(git_http, tmp_path / "checkout")
    active = "    volumes:\n      - ./uploads:/uploads\n      - records:/records\n"
    volumes = "volumes:\n  records: {}\n"
    repo.publish({
        COMPOSE: "services:\n" + web(active + "      - ./legacy:/srv\n") + volumes,
        "Dockerfile": dockerfile(), "index.html": new_page,
    })
    app = register(bench, repo, ports_exposes="8080", health_check_enabled=False)
    route = "applications/" + app
    _finish(bench, queue(bench, app))
    first = part(bench, app)
    run_in(first, "sh", "-ec", 'echo "$1" > /srv/index.html', "write", old_page)
    check(run_in(first, "cat", "/srv/index.html") == old_page, "Could not save the old page")

    # Establish a normal Compose deployment with one retired directory and two active mounts.
    repo.publish({COMPOSE: "services:\n" + web(active) + volumes})
    _finish(bench, queue(bench, app))
    current = part(bench, app)
    bench.step = "Verify that Compose no longer uses the old page folder"
    files = bench.api("GET", route + "/storages")["file_storages"]
    check(any(row["mount_path"] == "/srv" and row.get("is_detached_from_compose") for row in files)
          and all(m["Destination"] != "/srv" for m in current["Mounts"]),
          "The old folder was not detached before the build pack change")
    legacy = "/data/coolify/" + route + "/legacy"
    check(_host_output("cat", legacy + "/index.html").strip() == old_page.encode(),
          "The old page did not survive the Compose edit on the server")
    marker = _save_markers(bench, current)

    save(bench, app, build_pack="dockerfile")
    _finish(bench, queue(bench, app))
    bench.step = "Check the active storage and the page served by the Dockerfile image"
    container = _one(docker, route)
    storage = bench.api("GET", route + "/storages")
    for key, path in (("persistent_storages", "/records"), ("file_storages", "/uploads")):
        check(any(row["mount_path"] == path for row in storage[key]), f"The saved mount at {path} is missing")
        check(_read_file(docker, container, path + "/marker") == marker, f"The marker at {path} is missing")
    page = _read_file(docker, container, "/srv/index.html")
    attached = any(m["Destination"] == "/srv" and m["Source"] == legacy for m in inspect(container)["Mounts"])
    check(not attached, f"Dockerfile mounted the detached folder again. Old page visible={page == old_page}")
    check(page == new_page, "The Dockerfile page is missing or has unexpected content")


# The one-click template treats Qdrant as an application until the user converts it.
# Service/Index.php:587-598 and ConvertServiceSubResource.php:40-45 replace the part.
# ServiceApplication.php:90-93 (Go dashboard: 93-96) drops both storage records.
def test_PRSS_97(bench, page):
    """Keep the volume and snapshot directory listed when converting one-click Qdrant to a database."""
    server = host(bench)
    project, env = _project(bench)
    bench.step = "Create one-click Qdrant and add a directory for its snapshots"
    uuid = bench.api("POST", "services", 201, dict(project_uuid=project, environment_uuid=env,
                     server_uuid=server, type="qdrant", name=name(), instant_deploy=False))["uuid"]
    route = "services/" + uuid
    raw = bench.api("GET", route)["docker_compose_raw"]
    compose, count = re.subn(r"(?m)^( +)- +[^\n]*/qdrant/storage[^\n]*$",
                             r"\g<0>\n\1- ./snapshots:/qdrant/snapshots", raw)
    check(count == 1, "The Qdrant template has no single storage mount")
    _edit(bench, route, compose)
    check([part["name"] for part in _rows(bench, route)] == ["qdrant"], "Qdrant is not an application")
    bench.api("POST", route + "/start", 200, {})
    source = running(bench, "qdrant-" + uuid)
    volume = volume_at(source, "/qdrant/storage")
    check(volume and any(m["Type"] == "bind" and m["Destination"] == "/qdrant/snapshots"
                         for m in source["Mounts"]), "Docker did not mount both Qdrant paths")

    def listed():
        storage = bench.api("GET", route + "/storages")
        return (any(row["name"] == volume for row in storage["persistent_storages"]),
                any(row["mount_path"] == "/qdrant/snapshots" for row in storage["file_storages"]))

    check(all(listed()), "Coolify did not list both mounts before conversion")
    marker = name()
    paths = ("/qdrant/storage/marker", "/qdrant/snapshots/marker")
    for path in paths:
        run_in(source, "sh", "-ec", 'echo "$1" > "$2"', "write", marker, path)
        check(_read_file(docker, source["Id"], path) == marker, "Qdrant did not save both markers")

    visit(bench, page, f"/project/{project}/environment/{env}/service/{uuid}")
    bench.step = "Convert the running Qdrant part to a database in Resource settings"
    table = page.get_by_role("link", name="Open Qdrant settings", exact=True)
    grid = page.get_by_role("button", name="Resource settings", exact=True)
    shown(table.or_(grid).filter(visible=True), "the Qdrant settings").click()
    action = "Convert to Database"
    shown(page.get_by_role("button", name=action, exact=True), "the conversion button").click()
    dialog = shown(page.get_by_role("dialog", name=action, exact=True), "the conversion dialog")
    fields = dialog.locator('input[type="text"]:not([readonly])').filter(visible=True)
    advance = dialog.get_by_role("button", name="Continue", exact=True).filter(visible=True)
    if not fields.count() and advance.count():
        advance.first.click()
    shown(fields, "the application name field").fill("Qdrant")
    button = shown(dialog.get_by_role("button", name=re.compile("^(Continue|Confirm)$")).filter(visible=True),
                   "the conversion confirmation")
    needs_password = button.inner_text().strip() == "Continue"
    button.click()
    if needs_password:
        shown(dialog.locator('input[type="password"]'), "the password field").fill(os.environ["BENCH_PASSWORD"])
        shown(dialog.get_by_role("button", name="Confirm", exact=True), "the final confirmation").click()
    wait(lambda: any(row["name"] == "qdrant" for row in _rows(bench, route, "databases")),
         "Qdrant to appear as a database", 30)
    bench.step = "Compare the storage list and both files before and after a restart"
    saved = listed()
    check(all(_read_file(docker, source["Id"], path) == marker for path in paths),
          "A Qdrant marker was lost during conversion")
    [restarted] = _restart(bench, route, source, settled=False)
    check(all(_read_file(docker, restarted["Id"], path) == marker for path in paths),
          "A Qdrant marker was lost on the first restart after conversion")
    restored = listed()
    check(all(saved) and all(restored),
          f"Both files survived. Listed (volume, directory) after conversion = {saved}, after restart = {restored}")


# A single file mount differs from the directory in PRSS-95. The clone gets the saved text
# or a placeholder for a binary file. See helpers/services.php:775-784, LocalFileVolume.php:387-396,
# cloneresource/service.go:115-120 and dockerconf/files.go:273-277.
def test_PRSS_98(bench):
    """Keep an uploaded ZIP file and a named volume in a local service clone after deleting the original."""
    compose = "services:\n" + web("""    volumes:
      - records:/records
      - type: bind
        source: ./upload.zip
        target: /upload.zip
        is_directory: false
        content: ''
""") + "volumes:\n  records: {}\n"
    route, [source] = service(bench, compose, "web")
    _resource_status(bench, route, "running", 55)
    original_volume = volume_at(source, "/records")
    original_file = "/data/coolify/" + route + "/upload.zip"
    check(original_volume and _file_exists(original_file), "The service needs a named volume and a regular file")
    bench.step = "Save a marker in an uploaded archive and a separate named volume"
    marker = name()
    run_in(source, "python", "-c", """import sys, zipfile
from pathlib import Path
with zipfile.ZipFile('/upload.zip', 'w') as archive:
    archive.writestr('marker', sys.argv[1])
Path('/records/marker').write_text(sys.argv[1])
""", marker)

    def archive_state(container):
        return run_in(container, "python", "-c", """import sys, zipfile
from pathlib import Path
path = Path('/upload.zip')
if not path.is_file():
    print('missing file')
elif not path.stat().st_size:
    print('empty file')
elif not zipfile.is_zipfile(path):
    print('invalid archive')
else:
    with zipfile.ZipFile(path) as archive:
        print('matched' if 'marker' in archive.namelist() and archive.read('marker') == sys.argv[1].encode()
              else 'different marker')
""", marker)

    check(archive_state(source) == "matched" and _read_file(docker, source["Id"], "/records/marker") == marker,
          "The original service did not save both markers")
    copy = _local_clone(bench, route, volumes=True)
    [volume] = _mounted(bench, copy, "/records")
    check(volume["name"] != original_volume, "The clone shares the original volume")
    wait(lambda: "marker" in (_volume_files(docker, volume["name"], "service") or set()),
         "the named volume copy on localhost", 60)
    resumed = running(bench, source["Name"].lstrip("/"))
    check(archive_state(resumed) == "matched", "The original lost its uploaded archive during cloning")
    clone = inspect(_local_service(bench, copy))
    check(volume_at(clone, "/records") == volume["name"]
          and _read_file(docker, clone["Id"], "/records/marker") == marker,
          "The clone did not read its own copy of the named volume")
    before = archive_state(clone)

    bench.step = "Delete only the original service with its volumes and configuration"
    bench.api("DELETE", route + "?delete_volumes=true&delete_configurations=true&docker_cleanup=false")
    wait(lambda: not _volume_exists(original_volume) and not _file_exists(original_file),
         "removal of the original volume and upload", 65)
    bench.step = "Read the archive and volume from the surviving clone"
    check(_read_file(docker, clone["Id"], "/records/marker") == marker,
          "Deleting the original lost the marker in the clone's named volume")
    after = archive_state(clone)
    check(before == after == "matched",
          f"The named volume survived. Uploaded ZIP before deletion = {before}, after deletion = {after}")
