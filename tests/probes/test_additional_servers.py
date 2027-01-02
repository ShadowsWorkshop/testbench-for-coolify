"""Check what one application serves on the main and additional Docker hosts."""

import subprocess
import time

import pytest

from ..bench import check, docker, name, wait
from ..deployment import queue, set_marker
from ..running import inspect
from . import test_second_server as second
from .test_build_server import _limit, builder  # noqa: F401 (host, registry and 105 s limit)
from .test_builds import save
from .test_mounts import _mount, _update
from .test_running_backups import _file_exists, _host_output
from .test_status import ACTIVE, _app, _location, _uuid


HOSTS = (docker, second._inside)
FINISHED = ("finished", "finished")


@pytest.fixture(scope="module")
def additional(instance, builder):
    # Reuse the second daemon and its registry. Allow it to run the application
    # before attaching any destinations. The host fixture restores its old role.
    instance.step = "Enable deployments on the empty second host"
    server = "servers/" + builder
    instance.api("PATCH", server, 201, {"server_role": "both"})
    check(instance.api("GET", server)["settings"]["server_role"] == "both",
          "Control failed. The second server cannot run applications")
    return second._destination(instance, builder)


def _attach(bench, app, destination):
    bench.step = "Attach the second host to the application"
    bench.api("POST", app + "/destinations", 201, {"destination_uuid": destination})


def _result(bench, app, parent):
    # A finished main deployment can still have a queued child. Match this
    # request on both servers before reading either copy of the application.
    deadline = time.monotonic() + 60

    def status(row):
        if not row:
            return "absent"
        state = row["status"]
        return state if state in ACTIVE + ("finished", "failed", "cancelled-by-user", "skipped") else "other"

    def ended():
        rows = bench.api("GET", "deployments/applications/" + _uuid(app))["deployments"]
        main = status(next((r for r in rows if r["deployment_uuid"] == parent), None))
        other = status(next((r for r in rows if r.get("parent_deployment_uuid") == parent), None))
        bench.step = f"Wait for both deployments. Main {main}, additional {other}"
        pending = main in ACTIVE or main == "absent" or other in ACTIVE or (main == "finished" and other == "absent")
        if not pending or time.monotonic() >= deadline:
            return main, other

    return wait(ended, "the two deployments to end", 65)


def _read(engine, app, choices, path="/"):
    ids = second._app_ids(engine, app)
    if len(ids) != 1:
        return f"{len(ids)} running"
    try:
        if path is None:
            value = engine("exec", ids[0], "sh", "-c", 'printf %s "$TEST_MARKER"')
        else:
            value = engine("exec", ids[0], "wget", "-T", "2", "-qO-", "http://127.0.0.1" + path)
    except subprocess.CalledProcessError:
        return "unavailable"
    return choices.get(value, "unexpected")


def _compare(bench, app, parent, choices, expected, *, path="/", control=False):
    states = _result(bench, app, parent)
    what = "runtime setting" if path is None else "HTTP page"
    bench.step = "Compare the " + what + " on both servers"
    deadline = time.monotonic() + 4

    def read_both():
        pair = tuple(_read(engine, app, choices, path) for engine in HOSTS)
        if "unavailable" not in pair or time.monotonic() >= deadline:
            return pair

    main, other = wait(read_both, "both application replies", 8)
    prefix = "Control failed" if control else "Actual"
    check(states == FINISHED and main == other and main in expected,
          f"{prefix}. Main {states[0]}, {what} {main}. Additional {states[1]}, {what} {other}. "
          f"Expected both to serve the same version ({' or '.join(expected)})")


def _images(bench):
    bench.step = "Publish two small releases with distinct home pages in the test registry"
    image = "localhost:18500/" + name()
    for tag in ("first", "second"):
        ref = image + ":" + tag
        subprocess.run(["docker", "build", "-q", "-t", ref, "-"], input=second._page_source(tag),
                       text=True, capture_output=True, check=True, timeout=30)
        docker("push", ref)
    return image


def _site(bench, destination, image, tag):
    data = _location(bench) | dict(ports_exposes="80", autogenerate_domain=False, health_check_enabled=False,
                                   docker_registry_image_name=image, docker_registry_image_tag=tag)
    app = "applications/" + bench.api("POST", "applications/dockerimage", 201, data)["uuid"]
    _attach(bench, app, destination)
    return app


def test_PRPJ_10(bench, additional):
    """Keep the rolled back release on both servers when the user clicks Restart."""
    # PHP ApplicationDeploymentJob.php:958-964,4616-4629 and Go deploy/packs.go:102-111,
    # deploy/servers.go:315-318 pass the rollback flag to the child but omit the restart flag.
    app = _site(bench, additional, _images(bench), "second")
    versions = {"first": "first", "second": "second"}
    _compare(bench, app, queue(bench, _uuid(app)), versions, ("second",), control=True)
    bench.step = "Choose the previous image in the rollback list"
    images = bench.api("GET", app + "/rollback-images")["images"]
    check(any(r["tag"] == "first" and not r["is_current"] for r in images),
          "Control failed. The previous local release is missing from the rollback list")
    rollback = bench.api("POST", app + "/rollback", 200, {"commit": "first"})
    _compare(bench, app, rollback["deployment_uuid"], versions, ("first",), control=True)
    check(bench.api("GET", app)["docker_registry_image_tag"] == "second",
          "Control failed. Rollback changed the saved release tag")
    _compare(bench, app, queue(bench, _uuid(app), restart=True), versions, ("first",))


def test_PRPJ_11(bench, additional):
    """Serve the edited file when a previously stopped additional server rejoins the application."""
    # PHP LocalFileVolume.php:844-849, EnsureContentFilesOnServer.php:51-54.
    # Go storages/server.go:32-43, dockerconf/files.go:175-181. An existing file is skipped.
    app = _app(bench, _location(bench))
    mount = "/usr/share/nginx/html/offer.txt"
    original, edited = name(), name()
    offers = {original: "original", edited: "edited"}
    file = _mount(bench, _uuid(app), mount, content=original)
    _attach(bench, app, additional)
    _compare(bench, app, queue(bench, _uuid(app)), offers, ("original",), path="/offer.txt", control=True)
    container = inspect(second._one(docker, app))
    source = next((m["Source"] for m in container["Mounts"] if m["Destination"] == mount), None)
    check(source and _file_exists(source), "Control failed. The main server has no managed file")
    # Stop both copies before detaching. A live container left by detach is a separate case.
    bench.step = "Stop the application and remove the idle destination"
    bench.api("POST", app + "/stop?docker_cleanup=false", 200, {})
    wait(lambda: all(not second._app_ids(engine, app) for engine in HOSTS), "both sites to stop", 25)
    bench.api("DELETE", app + "/destinations/" + additional)
    rows = bench.api("GET", app + "/destinations")
    check(len(rows) == 1 and rows[0]["is_primary"], "Control failed. The second server is still attached")
    _update(bench, _uuid(app), file, content=edited)
    bench.step = "Wait for the file save to reach the main server before reattaching"
    wait(lambda: _file_exists(source) and _host_output("cat", source).decode().strip() == edited,
         "the new offer on the main server", 20)
    _attach(bench, app, additional)
    _compare(bench, app, queue(bench, _uuid(app)), offers, ("edited",), path="/offer.txt")


def _during_rollout(bench, app, change):
    # The readiness file represents application startup. Make the change after
    # the main container starts but before its health check lets the rollout continue.
    before = [second._one(engine, app) for engine in HOSTS]
    save(bench, app, health_check_enabled=True, health_check_type="cmd",
         health_check_command="test -f /tmp/ready", health_check_interval=1,
         health_check_timeout=2, health_check_retries=20, health_check_start_period=0)
    parent = queue(bench, _uuid(app))
    for engine, old, label in zip(HOSTS, before, ("main", "additional")):
        bench.step = "Wait for the replacement container on the " + label + " server"
        current = wait(lambda: next((cid for cid in second._app_ids(engine, app) if cid != old), None),
                       "the new " + label + " container", 30)
        try:
            if engine is docker:
                check(bench.api("GET", "deployments/" + parent)["status"] == "in_progress"
                      and second._app_ids(second._inside, app) == [before[1]],
                      "Control failed. The main server was no longer waiting for readiness")
                change()
        finally:
            engine("exec", current, "touch", "/tmp/ready")
    return parent


def test_PRPJ_12(bench, additional):
    """Serve one release on both servers when the registry publishes the next image during deployment."""
    # PHP ApplicationDeploymentJob.php:7143-7150,7181,4616-4629 and Go deploy/rolling.go:221-225,250,
    # deploy/servers.go:315-318. Each host pulls the mutable tag independently.
    image = _images(bench)
    latest = image + ":latest"
    docker("tag", image + ":first", latest)
    docker("push", latest)
    original = second._published_digest(image)
    app = _site(bench, additional, image, "latest")
    versions = {"first": "first", "second": "second"}
    _compare(bench, app, queue(bench, _uuid(app)), versions, ("first",), control=True)

    def publish():
        bench.step = "Publish the next release under the same registry tag during startup"
        docker("tag", image + ":second", latest)
        docker("push", latest)
        check(second._published_digest(image) != original, "Control failed. The registry still has the first image")

    _compare(bench, app, _during_rollout(bench, app, publish), versions, ("first",))


def test_PRPJ_13(bench, additional):
    """Apply one runtime setting on both servers when a user edits it during deployment."""
    # PHP ApplicationDeploymentJob.php:2900,4104-4107,4616-4629 and Go deploy/environment.go:186-188,
    # deploy/servers.go:315-318. The child reads the saved settings again after the main health check.
    app = _app(bench, _location(bench))
    original, edited = name(), name()
    settings = {original: "original", edited: "edited"}
    bench.api("POST", app + "/envs", 201, dict(key="TEST_MARKER", value=original, is_runtime=True, is_buildtime=False))
    _attach(bench, app, additional)
    _compare(bench, app, queue(bench, _uuid(app)), settings, ("original",), path=None, control=True)

    def edit():
        bench.step = "Save a new runtime setting before the main server finishes starting"
        set_marker(bench, _uuid(app), edited)

    parent = _during_rollout(bench, app, edit)
    _compare(bench, app, parent, settings, ("original", "edited"), path=None)


def test_PRPJ_14(bench, additional):
    """Delete the application and its configuration folder from both servers."""
    # PHP DeleteResourceJob.php:75-77,102-105 calls Application.php:763-775 on the primary.
    # Go jobs/misc/delete_resource.go:262-277 removes the folders on all stopped servers.
    app = _app(bench, _location(bench))
    marker = name()
    bench.api("POST", app + "/envs", 201, dict(key="TEST_MARKER", value=marker, is_runtime=True, is_buildtime=False))
    _attach(bench, app, additional)
    _compare(bench, app, queue(bench, _uuid(app)), {marker: "saved"}, ("saved",), path=None, control=True)
    folder = "/data/coolify/applications/" + _uuid(app)

    def files():
        # Report presence only. Do not read either environment file.
        main = _host_output("test", "-d", folder, allow_missing=True) is not None
        other = docker("exec", second.BOX, "sh", "-c",
                       'if test -f "$1/.env"; then echo file; elif test -d "$1"; then echo folder; fi',
                       "sh", folder)
        check(other in ("file", "folder", ""), "Could not identify the additional configuration folder")
        return ("file" if _file_exists(folder + "/.env") else "folder" if main else "gone", other or "gone")

    bench.step = "Verify the generated configuration files on both servers"
    wait(lambda: files() == ("file", "file"), "both environment files before deletion", 12)
    bench.step = "Delete the application with configuration removal enabled"
    bench.api("DELETE", app + "?delete_configurations=true&docker_cleanup=false")
    # A 404 alone only proves that the application has disappeared from the dashboard.
    deadline = time.monotonic() + 25

    def removed():
        gone = bench.http.get(app).status_code == 404
        counts = tuple(len(second._app_ids(engine, app, stopped=True)) for engine in HOSTS)
        config = files()
        if time.monotonic() >= deadline or (gone and counts == (0, 0) and config == ("gone", "gone")):
            return gone, counts, config

    gone, counts, config = wait(removed, "the application deletion job to finish", 30)
    check(gone and counts == (0, 0) and config == ("gone", "gone"),
          f"Actual. Removed from Coolify {gone}. Main containers {counts[0]}, configuration {config[0]}. "
          f"Additional containers {counts[1]}, configuration {config[1]}. Expected both folders and containers gone")
