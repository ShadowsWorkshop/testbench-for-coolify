"""Check user files after changes to an application or service."""

from ..bench import check, docker, name, wait
from ..deployment import queue
from ..running import inspect, running, service
from .test_compose_apps import COMPOSE, Repository, part, register, run_in, web
from .test_compose_apps import git_http  # noqa: F401
from .test_config_resources import _applied, _document, _named, _send, _status
from .test_copies import _mounted
from .test_running_backups import _file_exists, _host_output
from .test_running_databases import REDIS
from .test_second_server import _destination, _finish, _inside, _one, _read_file, _remote_container, _volume_files
from .test_second_server import remote, second_server  # noqa: F401
from .test_status import NGINX, _status as _resource_status
from .test_switches import dockerfile, save


# ApplicationAdapter.php:628 and Application.php:763-774 remove the configuration tree.
# Go projectconfig/apply.go:533-535 and jobs/misc/delete_resource.go:266-275 do the same.
def test_PRSS_94(bench, git_http, tmp_path):
    """Keep uploaded files when removing a Compose application from coolify.json without deleting its data."""
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: "services:\n" + web("    volumes:\n      - ./uploads:/uploads\n")})
    kept = {"cache": {"type": "redis", "name": name(), "image": REDIS}}
    title = name()
    site = {
        "type": "application", "name": title,
        "source": {"repository": repo.url, "branch": "main"},
        "build": {"pack": "dockercompose", "compose_location": "/" + COMPOSE},
        "settings": {"is_git_shallow_clone_enabled": False},
    }
    _, link = _applied(bench, kept | {"site": site})
    route = _named(bench, "applications", title)
    bench.step = "Wait for the first deployment of the Git Compose application"

    def deployed():
        rows = bench.api("GET", "deployments/" + route)["deployments"]
        if not rows or rows[0]["status"] in ("queued", "pending", "in_progress"):
            return False
        check(rows[0]["status"] == "finished", "The first Compose deployment failed")
        return True

    wait(deployed, "the initial deployment", 100)
    current = part(bench, route.split("/")[1])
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

    revision = _send(bench, link, _document(kept))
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
