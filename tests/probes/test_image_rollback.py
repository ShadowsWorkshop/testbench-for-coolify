"""Compare the rollback choices with the images and HTTP replies on the disposable runner."""

import json
import subprocess

import httpx
import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded, queue
from ..running import IMAGE, inspect
from . import test_builds as builds
from . import test_running_releases as releases
from . import test_running_upkeep as upkeep
from . import test_switches as apps
from .test_compose_apps import docker_checked, git, git_http  # noqa: F401 (pytest fixture)


@pytest.fixture(scope="module")
def registry(instance):
    # ci/prepare.sh does not start its fixture registry for PRSJ. Use the same pinned image.
    instance.step = "Start the runner's local image registry"
    if not inspect("fixture-registry"):
        docker_checked("The runner registry did not start", "run", "-d", "--name", "fixture-registry",
                       "-p", "127.0.0.1:5000:5000", "registry:2.8.3")

    def ready():
        try:
            return httpx.get("http://127.0.0.1:5000/v2/", timeout=2, trust_env=False).status_code == 200
        except httpx.TransportError:
            return False

    wait(ready, "the local registry to respond", 20)
    return "localhost:5000/"


def _tags(repository):
    repo = repository.removeprefix("localhost:5000/")
    reply = httpx.get(f"http://127.0.0.1:5000/v2/{repo}/tags/list", timeout=5, trust_env=False)
    check(reply.status_code == 200, f"The fixture registry returned HTTP {reply.status_code} for its tag list")
    return set(reply.json()["tags"] or [])


def _image(reference):
    try:
        return json.loads(docker("image", "inspect", reference))[0]["Id"]
    except subprocess.CalledProcessError:
        return None


def _images(bench, app):
    bench.step = "Read the rollback choices"
    rows = bench.api("GET", f"applications/{app}/rollback-images")["images"]
    return {row["tag"]: row["source"] if row["source"] in ("registry", "local") else "unknown"
            for row in rows if not row["is_current"]}


def _available(bench, app, tag, reference, image):
    check(_image(reference) == image, "The previous tag no longer points to the first image before rollback")
    source = _images(bench, app).get(tag)
    check(source == "local", f"The first image is on disk. Rollback choice {source or 'absent'}")


def _finish(bench, uuid, action):
    bench.step = action

    def ended():
        status = releases.status(bench, uuid)
        state = status if status in ("queued", "in_progress", "finished", "failed", "cancelled") else "unknown"
        bench.step = f"{action}. Last status {state}"
        return None if state in ("queued", "in_progress") else state

    return wait(ended, "a terminal deployment status", 65)


def _rollback(bench, app, tag):
    bench.step = "Choose the earlier local image from the rollback list"
    response = bench.http.post(f"applications/{app}/rollback", json={"commit": tag})
    if response.status_code != 200:
        return f"refused with HTTP {response.status_code}"
    uuid = response.json().get("deployment_uuid")
    if not uuid:
        return "returned HTTP 200 without a deployment"
    return _finish(bench, uuid, "Wait for rollback")


def _live(bench, app):
    bench.step = "Read the application response and running image ID"

    def answered():
        ids = releases.release_ids(app)
        if len(ids) != 1:
            return None
        row = inspect(ids[0])
        if row and row["State"]["Running"]:
            page = releases.in_container(row, "wget", "-qO-", "http://127.0.0.1:8080/")
            if page is not None:
                return row, page if page in ("first", "second", "third") else "unknown"

    try:
        return wait(answered, "a response from one application container", 15)
    except CheckFailed:
        raise CheckFailed(f"Running containers {len(releases.release_ids(app))}, no single HTTP reply") from None


def _deploy(bench, app, expected):
    state = _finish(bench, queue(bench, app), f"Deploy the {expected} release")
    check(state == "finished", f"The {expected} deployment ended as {state}")
    row, page = _live(bench, app)
    check(page == expected, f"The {expected} deployment finished but served the {page} page")
    return row["Image"]


def _head(repo):
    return git("-C", repo.checkout, "rev-parse", "HEAD")


def _first(bench, git_http, tmp_path, *, extra="", **settings):
    bench.step = "Publish a Dockerfile and the first page in the test repository"
    repo = apps.publish(git_http, tmp_path, {"Dockerfile": apps.dockerfile(extra=extra), "index.html": "first"})
    app = apps.register(bench, repo, **(builds.health(8080) | settings))
    return repo, app, _head(repo)


def _second(bench, repo, app):
    bench.step = "Publish a second page on the same branch"
    repo.publish({"index.html": "second"})
    return _head(repo), _deploy(bench, app, "second")


def _cleanup(bench):
    # The existing cleanup helper keeps this fixture image in use while Docker prunes.
    if not _image(IMAGE):
        docker_checked("The cleanup fixture image did not build", "build", "-q", "-t", IMAGE, "fixtures")
    route = upkeep._server(bench) + "/docker-cleanup"
    original = bench.api("GET", route)["disable_application_image_retention"]
    if original:
        bench.api("PATCH", route, 200, {"disable_application_image_retention": False})
    try:
        upkeep._cleanup(bench, route, delete_unused_volumes=False, delete_unused_networks=False)
    finally:
        if original:
            bench.api("PATCH", route, 200, {"disable_application_image_retention": True})


def test_PRSJ_34(bench, registry):
    """Roll back an inline Dockerfile application to the earlier dated image offered by Coolify."""
    repository = registry + name()
    first, second = "20261201", "20261202"

    def recipe(page):
        return apps.dockerfile().replace("COPY index.html /srv/index.html",
                                         f"RUN mkdir -p /srv && printf {page} > /srv/index.html")

    route = builds.inline(bench, recipe("first"), docker_registry_image_name=repository,
                          docker_registry_image_tag=first)
    app = route.split("/")[1]
    original = _deploy(bench, app, "first")
    builds.save(bench, route, dockerfile=encoded(recipe("second")), docker_registry_image_tag=second)
    current = _deploy(bench, app, "second")
    check({first, second} <= _tags(repository), "The registry did not receive both dated release tags")
    _available(bench, app, first, repository + ":" + first, original)
    state = _rollback(bench, app, first)
    live, page = _live(bench, app)
    image = "first" if live["Image"] == original else "second" if live["Image"] == current else "rebuilt"
    check(state == "finished" and image == "first" and page == "first",
          f"Rollback to the first tag {state}. Running image {image}, HTTP page {page}")


def test_PRSJ_35(bench, git_http, tmp_path):
    """Use the previous local Dockerfile image when the application's Git repository is unavailable."""
    repo, app, old = _first(bench, git_http, tmp_path)
    original = _deploy(bench, app, "first")
    _second(bench, repo, app)
    source = git_http[0] / repo.url.rsplit("/", 1)[1]
    offline = source.with_suffix(".offline")
    bench.step = "Take only this test repository offline"
    source.rename(offline)
    try:
        status = httpx.get(repo.url + "/info/refs", timeout=4, trust_env=False).status_code
        check(status == 404, f"The Git fixture still answered HTTP {status} for the old repository")
        _available(bench, app, old, app + ":" + old, original)
        state = _rollback(bench, app, old)
        live, page = _live(bench, app)
    finally:
        offline.rename(source)
    if state != "finished" or page != "first" or live["Image"] != original:
        # Retry the same selection with Git available to distinguish the outage from a bad image.
        retry = _rollback(bench, app, old)
        after, recovered = _live(bench, app)
        same = after["Image"] == original
        raise CheckFailed(f"Git offline, rollback {state}, HTTP page {page}. Git back, rollback {retry}, "
                          f"HTTP page {recovered}, original image restored {same}")


def test_PRSJ_36(bench, git_http, tmp_path):
    """Keep the original build when rolling back with a pending change to a build variable."""
    extra = 'ARG PAGE_THEME\nRUN printf "%s" "$PAGE_THEME" > /srv/theme\n'
    repo, app, old = _first(bench, git_http, tmp_path, extra=extra)
    route = "applications/" + app
    apps.save(bench, app, use_build_secrets=False)
    builds.variable(bench, route, "PAGE_THEME", "blue")
    original = _deploy(bench, app, "first")
    check(releases.in_container(_live(bench, app)[0], "cat", "/srv/theme") == "blue",
          "The original image did not contain the blue theme")
    _second(bench, repo, app)
    bench.step = "Save a new build variable without deploying it"
    bench.api("PATCH", route + "/envs", 201, dict(key="PAGE_THEME", value="red", is_buildtime=True, is_runtime=False))
    reference = app + ":" + old
    _available(bench, app, old, reference, original)
    state = _rollback(bench, app, old)
    live, page = _live(bench, app)
    theme = releases.in_container(live, "cat", "/srv/theme")
    theme = theme if theme in ("blue", "red") else "missing or different"
    same = live["Image"] == original
    intact = _image(reference) == original
    check(state == "finished" and same and intact and page == "first" and theme == "blue",
          f"Rollback {state}, HTTP page {page}, built theme {theme}, original image running {same}, "
          f"old tag still points to original image {intact}")


def test_PRSJ_37(bench, git_http, tmp_path):
    """Keep one good rollback image after a newer release fails its health check."""
    repo, app, old = _first(bench, git_http, tmp_path, extra="RUN printf ready > /srv/ready\n",
                            health_check_path="/ready")
    apps.save(bench, app, docker_images_to_keep=1)
    original = _deploy(bench, app, "first")
    _, current = _second(bench, repo, app)
    bench.step = "Publish a release that no longer serves the health page"
    repo.publish({"Dockerfile": apps.dockerfile(), "index.html": "third"})
    bad = _head(repo)
    apps.save(bench, app, health_check_retries=2)
    state = _finish(bench, queue(bench, app), "Wait for the third release with a missing health page")
    check(state == "failed", f"The release without the health page ended as {state}")
    live, page = _live(bench, app)
    check(live["Image"] == current and page == "second", f"After the third release failed, HTTP page {page}")
    good_ref, bad_ref = app + ":" + old, app + ":" + bad
    _available(bench, app, old, good_ref, original)
    check(_image(bad_ref), "The failed deployment left no tagged image for cleanup")
    bench.step = "Check that no container still uses the failed image before cleanup"
    wait(lambda: not docker("ps", "-aq", "--filter", "ancestor=" + bad_ref),
         "the failed container to be removed", 12)
    _cleanup(bench)
    listed = _images(bench, app)
    kept = _image(good_ref) == original
    live, page = _live(bench, app)
    check(kept and listed.get(old) == "local" and live["Image"] == current and page == "second",
          f"Keep 1 after health failure. Previous good image on disk {kept}, listed {old in listed}. "
          f"Failed image on disk {bool(_image(bad_ref))}, listed {bad in listed}. HTTP page {page}")


def test_PRSJ_38(bench, git_http, tmp_path, registry):
    """Keep one previous local image when the running release also has the latest tag."""
    repo, app, old = _first(bench, git_http, tmp_path)
    repository = registry + name()
    apps.save(bench, app, docker_registry_image_name=repository, docker_registry_image_tag="latest",
              docker_images_to_keep=1)
    original = _deploy(bench, app, "first")
    tip, current = _second(bench, repo, app)
    check({old, tip, "latest"} <= _tags(repository), "The registry did not receive both commits and latest")
    first, second, alias = (repository + ":" + tag for tag in (old, tip, "latest"))
    _available(bench, app, old, first, original)
    check(_image(second) == _image(alias) == current, "The running image did not have both tags before cleanup")
    _cleanup(bench)
    source = _images(bench, app).get(old, "absent")
    kept = _image(first) == original
    live, page = _live(bench, app)
    in_registry = old in _tags(repository)
    check(kept and source == "local" and live["Image"] == current and page == "second",
          f"Keep 1 with latest. First image on disk {kept}, rollback choice {source}, "
          f"first tag in registry {in_registry}, latest points to running image "
          f"{_image(alias) == live['Image']}. HTTP page {page}")


def test_PRSJ_39(bench, git_http, tmp_path, registry):
    """Check the In registry label for a release made before the application used a registry."""
    repo, app, old = _first(bench, git_http, tmp_path)
    original = _deploy(bench, app, "first")
    repository = registry + name()
    apps.save(bench, app, docker_registry_image_name=repository)
    tip, _ = _second(bench, repo, app)
    tags = _tags(repository)
    check(tip in tags, "The registry has no tag for the second release")
    source = _images(bench, app).get(old, "absent")
    local = _image(app + ":" + old) == original
    check(source != "registry" or old in tags,
          f"First release labelled In registry. First tag in registry {old in tags}, "
          f"second tag in registry {tip in tags}, original image still local {local}")
