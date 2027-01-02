"""Build on the disposable second host and serve the result on localhost.

Use the hunt-second-server fixtures. Both Docker daemons see the same test
registry. Only the deployment server has any application containers.
"""

from contextlib import contextmanager
import signal
import subprocess
import time

import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import queue, response_at
from ..running import host, inspect
from . import test_builds as builds
from . import test_second_server as second
from . import test_switches as apps
from .test_compose_apps import IMAGE, git
from .test_copies import _storage
from .test_running_backups import _file_exists, _host_output
from .test_status import NGINX, _uuid


@pytest.fixture(scope="module")
def builder(instance, request):
    # The original fixture publishes the registry port only for its own PRSS IDs.
    # Keep its host, SSH setup and registry and publish the port for this file.
    host(instance)
    instance.step = "Prepare the second Docker host for the build tests"
    second._build_host(request)
    box = second.BOX
    docker("run", "-d", "--init", "--privileged", "--tmpfs", "/run", "--network", "coolify",
           "--network-alias", second.ALIAS, "--name", box, "-p", "127.0.0.1:18500:18500", box)
    try:
        daemon = wait(second._ready, "the second Docker daemon", 25)
        check(daemon != docker("info", "--format", "{{.ID}}"), "Both hosts use the same Docker daemon")
        remote = second._register(instance)
        second._validate(instance, remote, True)
        with second._builder(instance, remote):
            yield remote
    finally:
        docker("rm", "-fv", box)


@pytest.fixture(autouse=True)
def _limit(builder):
    # Host preparation is shared. Bound the complete sequence of user actions.
    def expired(*_):
        raise CheckFailed("Actual check exceeded 105 seconds")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(105)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@contextmanager
def _fallback(bench, builder):
    # Changing the application's build setting would itself force a new build.
    # Change only the empty server's role. Its registry and image cache stay up.
    route = "servers/" + builder
    key = "is_build_server_fallback_enabled"
    before = bench.api("GET", "team")[key]
    bench.step = "Allow fallback and temporarily remove the dedicated build role"
    try:
        if not before:
            bench.api("PATCH", "team", 200, {key: True})
        bench.api("PATCH", route, 201, {"server_role": "both"})
        try:
            check(bench.api("GET", "team")[key] and bench.api("GET", route)["settings"]["server_role"] == "both",
                  "Control failed. The deployment server cannot take over the build")
            yield
        finally:
            bench.api("PATCH", route, 201, {"server_role": "build"})
    finally:
        if not before:
            bench.api("PATCH", "team", 200, {key: before})
    check(bench.api("GET", route)["settings"]["server_role"] == "build", "The build role did not return")


def _deploy(bench, route, *, restart=False):
    deployment = queue(bench, _uuid(route), restart=restart)
    bench.step = "Wait for the restart result" if restart else "Wait for the deployment result"

    def ended():
        row = bench.api("GET", "deployments/" + deployment)
        state = row["status"]
        if state in ("queued", "pending", "in_progress"):
            return None
        if state not in ("finished", "failed", "cancelled-by-user", "cancelled", "skipped"):
            state = "unknown"
        logs = str(row.get("logs") or "").lower()
        # Return only fixed labels. Never include deployment output in failures.
        flags = {label for label, phrase in (
            ("skipped", "build step skipped"),
            ("no container", "pre-deployment command: no running containers found"),
            ("missing helper", "no such container"),
            ("push failed", "failed to push image to docker registry"),
            ("git failed", "unable to access"),
        ) if phrase in logs}
        if row.get("build_server_id") is not None or "found a suitable build server" in logs:
            flags.add("builder")
        return state, flags, deployment

    return wait(ended, "a terminal deployment status", 80)


def _live(route, current, previous=None):
    """Return the container and a public label for the page the user actually gets."""
    def read():
        ids = second._app_ids(docker, route)
        if len(ids) != 1:
            return None
        try:
            page = docker("exec", ids[0], "wget", "-T", "2", "-qO-", "http://127.0.0.1/")
        except subprocess.CalledProcessError:
            return None
        return ids[0], "current" if page == current else "previous" if page == previous else "other"

    end = time.monotonic() + 5
    while not (result := read()):
        if time.monotonic() >= end:
            return None, "no single page"
        time.sleep(0.3)
    return result


def _control(bench, route, marker, *, remote=False):
    state, flags, _ = _deploy(bench, route)
    check(state == "finished" and ("builder" in flags) == remote,
          f"Control deployment {state}, expected remote build {remote}, observed {sorted(flags)}")
    container, page = _live(route, marker)
    check(page == "current", f"Control deployment {state}, HTTP page {page}")
    return container


def _image(engine, tag):
    try:
        return engine("image", "inspect", "-f", "{{.Id}}", tag)
    except subprocess.CalledProcessError:
        return None


def _remote_image(route, tag):
    check(not second._app_ids(second._inside, route, stopped=True),
          "An application container appeared on the build server")
    image = _image(second._inside, tag)
    check(image, "Control failed. The expected image tag is missing on the builder")
    return image


def test_PRPJ_05(bench, builder):
    """Restart the current Dockerfile release after a temporary fallback to local builds."""
    # PHP ApplicationDeploymentJob.php:850-875,2284-2287,2391-2404,2531-2548,7153-7157.
    # Go deploy/packs.go:30-45,254-288,325-335, build.go:23-42, rolling.go:226-232.
    route, image, first = second._registry_app(bench, bench.server)
    _control(bench, route, first, remote=True)
    tag = image + ":latest"
    cached = _remote_image(route, tag)
    original = second._published_digest(image)
    with _fallback(bench, builder):
        current = second._next_page(bench, route)
        live = _control(bench, route, current)
        published = second._published_digest(image)
        check(original != published and _remote_image(route, tag) == cached,
              "Control failed. The new release did not leave a distinct old image on the builder")

    state, flags, _ = _deploy(bench, route, restart=True)
    bench.step = "Compare the restarted site and registry with the last successful release"
    after, page = _live(route, current, first)
    registry = second._published_digest(image)
    version = "previous" if registry == original else "current" if registry == published else "other"
    check(state == "finished" and after != live and page == "current" and registry != original,
          f"Actual restart {state}, HTTP page {page}, registry {version}, container replaced {after != live}, "
          f"builder selected {'builder' in flags}, build skipped {'skipped' in flags}")


@pytest.fixture(scope="module")
def repository_host(instance, tmp_path_factory):
    # A private HTTP server on the outer network is reachable both from the
    # deployment helper and from the second host's nested Docker bridge.
    instance.step = "Serve only the temporary Git repositories to the two hosts"
    directory = tmp_path_factory.mktemp("builder-git")
    server = docker("run", "-d", "--rm", "--network", "coolify", "-v", f"{directory}:/repos:ro",
                    IMAGE, "python", "-m", "http.server", "8080", "--directory", "/repos")
    try:
        address = docker("inspect", "-f", "{{.NetworkSettings.Networks.coolify.IPAddress}}", server)
        check(address, "The temporary repository has no private address")
        origin = f"http://{address}:8080"
        wait(lambda: (reply := response_at(origin + "/")) and reply.status_code == 200,
             "a response from the Git fixture", 10)
        yield directory, origin
    finally:
        docker("rm", "-f", server)


def _git_app(bench, repo, *, dedicated=True, **fields):
    image = "localhost:18500/" + name()
    app = apps.register(bench, repo, ports_exposes="80", health_check_enabled=False,
                        docker_registry_image_name=image, use_build_server=dedicated, **fields)
    return "applications/" + app, image


def _tag(repo, image):
    return image + ":" + git("-C", repo.checkout, "rev-parse", "HEAD")


def test_PRPJ_06(bench, builder, repository_host, tmp_path):
    """Keep a changed build variable on the next deployment of the same Git commit after fallback."""
    # PHP ApplicationDeploymentJob.php:1692-1705,2312-2318,2391-2404,2531-2548.
    # Go deploy/packs.go:115-126,139-145,270-288,325-335 and application/snapshot.go:612-635.
    # Both builds succeeded. There is no failed deployment or change of commit.
    source = (f"FROM {NGINX}\nARG SHOP_THEME\n"
              'RUN printf "%s" "$SHOP_THEME" > /usr/share/nginx/html/index.html\n')
    repo = apps.publish(repository_host, tmp_path, {"Dockerfile": source})
    route, image = _git_app(bench, repo)
    builds.save(bench, route, use_build_secrets=False)
    builds.variable(bench, route, "SHOP_THEME", "blue")
    first = _control(bench, route, "blue", remote=True)
    tag = _tag(repo, image)
    cached = _remote_image(route, tag)
    first_id = docker("inspect", "-f", "{{.Image}}", first)
    with _fallback(bench, builder):
        bench.step = "Change only the build variable and publish the same commit on the deployment server"
        bench.api("PATCH", route + "/envs", 201,
                  dict(key="SHOP_THEME", value="green", is_buildtime=True, is_runtime=False))
        current = _control(bench, route, "green")
        current_id = docker("inspect", "-f", "{{.Image}}", current)
        check(current_id != first_id and _remote_image(route, tag) == cached,
              "Control failed. The same commit did not produce two different releases")

    state, flags, _ = _deploy(bench, route)
    bench.step = "Read the page built into the image after the builder returned"
    after, page = _live(route, "green", "blue")
    reverted = bool(after) and docker("inspect", "-f", "{{.Image}}", after) == first_id
    check(state == "finished" and page == "current" and not reverted,
          f"Actual deployment {state}, HTTP page {page}, first image back {reverted}, "
          f"builder selected {'builder' in flags}, build skipped {'skipped' in flags}")


def test_PRPJ_07(bench):
    """Run the pre-deployment command once in the existing container when builds move to another host."""
    # general.blade.php:498-499 promises the existing container.
    # PHP ApplicationDeploymentJob.php:852-857,4555,8156-8160 looks on the builder.
    # Go deploy/commands.go:77-92 switches to the deployment server first.
    route, image, first = second._registry_app(bench, bench.server, dedicated=False)
    _storage(bench, route, "/history")
    _control(bench, route, first)
    builds.save(bench, route, pre_deployment_command="cat /usr/share/nginx/html/index.html >> /history/releases")
    middle = second._next_page(bench, route)
    live = _control(bench, route, middle)
    path = "/history/releases"
    check(second._read_file(docker, live, path).splitlines() == [first],
          "Control failed. The local build did not record the previous release once")

    builds.save(bench, route, use_build_server=True)
    current = second._next_page(bench, route)
    state, flags, _ = _deploy(bench, route)
    bench.step = "Read the release history in the persistent volume of the running site"
    after, page = _live(route, current, middle)
    history = second._read_file(docker, after, path).splitlines() if after else []
    built = bool(_image(second._inside, image + ":latest"))
    skipped = "no container" in flags
    check(state == "finished" and built and page == "current" and history == [first, middle],
          f"Actual deployment {state}, remote image {built}, HTTP page {page}, "
          f"control records {history.count(first)}, new records {history.count(middle)}, "
          f"total {len(history)}, skipped for no running container {skipped}")


def test_PRPJ_08(bench, builder, repository_host, tmp_path):
    """Apply a runtime-only edit on restart of a static site with its image already present."""
    # PHP ApplicationDeploymentJob.php:2351-2365 creates the helper on the deployment host.
    # 3218-3233 switches back to the builder before 4064,6351-6360 use that helper.
    # Go deploy/packs.go:236-258, environment_files.go:35-42,77-82, rolling.go:82,
    # compose_file.go:131-133 and compose.go:131-135 make the same host change.
    marker = name()
    repo = apps.publish(repository_host, tmp_path, {"index.html": marker})
    route, image = _git_app(bench, repo, build_pack="static")
    _control(bench, route, marker, remote=True)
    tag = _tag(repo, image)
    _remote_image(route, tag)
    check(_image(docker, tag), "Control failed. The static site image is missing on the deployment server")

    def setting(method, value):
        bench.api(method, route + "/envs", 201, dict(key="SITE_REGION", value=value,
                                                    is_runtime=True, is_buildtime=False))

    def applied(container, value):
        return bool(container) and f"SITE_REGION={value}" in (inspect(container) or {}).get("Config", {}).get("Env", [])

    with _fallback(bench, builder):
        setting("POST", "east")
        state, _, _ = _deploy(bench, route, restart=True)
        live, page = _live(route, marker)
        check(state == "finished" and page == "current" and applied(live, "east"),
              f"Control restart {state}, HTTP page {page}, runtime edit applied {applied(live, 'east')}")

    setting("PATCH", "west")
    state, flags, deployment = _deploy(bench, route, restart=True)
    bench.step = "Compare the running static site and runtime setting after the builder returned"
    after, page = _live(route, marker)
    changed = applied(after, "west")
    helper = inspect(deployment)
    # The failed restart can leave its temporary helper on the deployment host.
    if state == "failed" and helper and helper["Name"] == "/" + deployment:
        docker("rm", "-f", helper["Id"])
    check(state == "finished" and page == "current" and changed,
          f"Actual restart {state}, HTTP page {page}, same container {after == live}, "
          f"runtime edit applied {changed}, helper on deployment server {bool(helper)}, "
          f"builder selected {'builder' in flags}, missing container logged {'missing helper' in flags}")


def test_PRPJ_09(bench, repository_host, tmp_path):
    """Copy the updated Git files to the deployment folder after switching to a separate builder."""
    # The public Git API supports preserve repository (ApplicationsController.php:738,2262-2264).
    # PHP ApplicationDeploymentJob.php:1692-1701,4074-4076,2040-2053 runs docker cp
    # on the deployment server while the checkout is in the helper on the builder.
    # Go deploy/packs.go:115-124, rolling.go:89-91, configuration_files.go:62-70.
    first, current = name(), name()
    source = f"FROM {NGINX}\nCOPY index.html /usr/share/nginx/html/index.html\n"
    repo = apps.publish(repository_host, tmp_path, {"Dockerfile": source, "index.html": first, "guide.txt": first})
    route, image = _git_app(bench, repo, dedicated=False, is_preserve_repository_enabled=True)
    path = "/data/coolify/applications/" + _uuid(route) + "/guide.txt"

    def guide():
        if not _file_exists(path):
            return "missing"
        data = _host_output("cat", path).strip()
        return "current" if data == current.encode() else "previous" if data == first.encode() else "other"

    _control(bench, route, first)
    # A local build writes the repository in the job's finally block, after "finished".
    wait(lambda: guide() == "previous", "the control copy of the Git file on the deployment host", 12)
    bench.step = "Publish a new page and guide in Git, then move the build to the second host"
    repo.publish({"index.html": current, "guide.txt": current})
    builds.save(bench, route, use_build_server=True)
    state, flags, _ = _deploy(bench, route)
    bench.step = "Read the deployed page and the separate Git file in the application folder"
    _, page = _live(route, current, first)
    copied = guide()
    built = bool(_image(second._inside, _tag(repo, image)))
    check(state == "finished" and built and page == "current" and copied == "current",
          f"Actual deployment {state}, new image on builder {built}, HTTP page {page}, "
          f"Git file on deployment host {copied}, missing container logged {'missing helper' in flags}")
