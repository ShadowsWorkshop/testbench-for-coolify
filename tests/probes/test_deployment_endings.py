"""Check what the application serves and what the user sees when a release goes wrong.

Source predictions for PHP v4.8.0-rc.2 and Go origin/laravel-go.
PHP job lines refer to app/Jobs/ApplicationDeploymentJob.php.
Go deployment files are under backend/internal/deploy/.

40. A failed Compose build should leave the old page in place. The final copy
    can change its mounted directory. PHP job 597–614, 1045–1067, 2040–2053.
    Go compose.go:93–112, lifecycle.go:148–172, configuration_files.go:63–76.
41. Wait for both replicas to be healthy together. Each passing replica drops
    out of the list. PHP job 4287–4302, 4104–4107. Go rolling_health.go:106–128,
    rolling.go:124–127.
42. One Git release should run one pre-command. PHP prepares its helper twice
    with build secrets. PHP job 4555–4564, 4835–4839. Go git.go:123–127 and
    helper_container.go:155–159 guard the second call.
43. A removed worker's command should never run on web. A single remaining
    service wins before the name check. PHP job 8112–8122, 8210–8226.
    Go commands.go:26–41, 95–109.
44. After undoing the edit, Restart should serve blue. PHP can reuse the red
    image left by the failed push. PHP job 1717–1725, 2391–2404, 2531–2544.
    Go packs.go:272–288 and backend/internal/application/snapshot.go:614–630
    check for this failed deployment and rebuild.
45. Both post-command failures should be visible. The failure message depends
    on output. PHP job 8235–8240. Go commands.go:107–115.

Dashboard references under resources/views/livewire/project/ for PHP and
resources/js/inertia/components/resource/ for Go.
40. application/general.blade.php:256–259, sections/ApplicationGeneral.svelte:544–546.
41. shared/health-checks.blade.php:8–17, sections/HealthCheck.svelte:87–108.
42, 43, 45. application/general.blade.php:494–514, sections/ApplicationGeneral.svelte:316,731–758.
44. application/heading.blade.php:152–166, ResourceLayout.svelte:618–628.
"""

import httpx

from ..bench import check, name, wait
from ..deployment import DOCKERFILE, queue
from ..running import inspect
from . import test_builds as builds
from . import test_compose_apps as compose
from . import test_running_releases as releases
from . import test_static_sites as sites
from . import test_switches as apps
from .test_compose_apps import docker_checked, git_http  # noqa: F401 (pytest fixture)


def _status(row):
    status = row.get("status")
    return status if status in ("queued", "pending", "in_progress", "finished", "failed",
                                "cancelled-by-user", "cancelled", "skipped") else "unknown"


def _end(bench, deployment):
    # A successful job sets finished before it runs the post command. The helper
    # leaves after that command and the final copy of the deployment files.
    def ended():
        row = bench.api("GET", "deployments/" + deployment)
        state = _status(row)
        bench.step = f"Wait for deployment cleanup. Last status {state}"
        if state in ("queued", "pending", "in_progress"):
            return None
        if inspect(deployment) is None:
            # The post command can finish between the status request and Docker inspect.
            final = bench.api("GET", "deployments/" + deployment)
            return _status(final), str(final.get("logs") or "")

    return wait(ended, "the deployment result and removal of its helper", 85)


def _first(bench, app):
    state, _ = _end(bench, queue(bench, app))
    check(state == "finished", f"First deployment ended as {state}")


def _page(container):
    if not container or not container["State"]["Running"]:
        return "offline"
    text = releases.in_container(container, "wget", "-T", "2", "-qO-", "http://127.0.0.1:8080/")
    if text is None:
        return "no reply"
    return text if text in ("first", "second", "blue", "red") else "other"


def test_PRSJ_40(bench, git_http, tmp_path):
    """Keep serving the previous site's files when a new Git Compose build fails."""
    stack = """services:
  web:
    build: .
    init: true
    command: [python, -m, http.server, '8080', --directory, /site]
    volumes:
      - ./public:/site:ro
"""
    base = f"FROM {compose.IMAGE}\n"
    repo = apps.publish(git_http, tmp_path, {
        compose.COMPOSE: stack, "Dockerfile": base, "public/index.html": "first",
    })
    app = compose.register(bench, repo, is_preserve_repository_enabled=True)
    _first(bench, app)
    old = compose.part(bench, app)
    check(any(m["Type"] == "bind" and m["Destination"] == "/site" for m in old["Mounts"]),
          "The first release has no site directory mounted from the repository")
    wait(lambda: _page(old) == "first", "the first page from the mounted directory", 12)

    bench.step = "Change the website and publish a Dockerfile that fails to build"
    repo.publish({"public/index.html": "second", "Dockerfile": base + "RUN false\n"})
    state, logs = _end(bench, queue(bench, app))
    bench.step = "Read the site through the original container after the failed build"
    current = inspect(old["Id"])
    running = bool(current and current["State"]["Running"])
    page = _page(current)
    built = "building required images" in logs
    check(built, f"Deployment {state}, no Compose build in the log, original container HTTP page {page}")
    check(state == "failed" and running and page == "first",
          f"Deployment {state}, reached build {built}, original container running {running}, HTTP page {page}")


def _health(container):
    row = inspect(container["Id"])
    status = row["State"].get("Health", {}).get("Status") if row and row["State"]["Running"] else "gone"
    return status if status in ("healthy", "unhealthy", "starting", "gone") else "unknown"


def test_PRSJ_41(bench):
    """Keep the old release when the two new replicas are never healthy at the same time."""
    app = sites._replica_app(bench)
    old = sites._deploy(bench, app, 2)
    sites._healthy(bench, old)
    old_ids = sites._ids(old)
    sites._version(bench, app, "second", method="POST")
    # Docker stops giving a replica its start period once that replica has passed.
    sites._save(bench, app, health_check_command="test -f /tmp/ready", health_check_start_period=60,
                health_check_interval=1, health_check_retries=1)
    deployment = queue(bench, app)
    bench.step = "Wait for the two replacement replicas to start"

    def pair():
        new = [row for row in sites._rows(app) if row["Id"] not in old_ids]
        return sorted(new, key=lambda row: row["Name"]) if len(new) == 2 else None

    first, second = wait(pair, "both replacement replicas", 60)
    bench.step = "Make only replica one ready and wait until Coolify checks replica two"
    sites._docker("exec", first["Id"], "touch", "/tmp/ready")

    def checking_second():
        row = bench.api("GET", "deployments/" + deployment)
        return "Replica 2 of 2" in str(row.get("logs")) and _health(first) == "healthy"

    wait(checking_second, "Coolify to start checking replica two", 25)
    bench.step = "Let replica one fail before replica two becomes ready"
    sites._docker("exec", first["Id"], "rm", "/tmp/ready")
    wait(lambda: _health(first) == "unhealthy", "Docker to mark replica one unhealthy", 12)
    status = _health(second)
    check(status == "starting", f"Replica one failed while replica two was {status}")
    sites._docker("exec", second["Id"], "touch", "/tmp/ready")
    state, logs = _end(bench, deployment)
    bench.step = "Compare the deployment result with the surviving containers and Docker health"
    running = sites._rows(app)
    survivors = len(old_ids & sites._ids(running))
    one, two = _health(first), _health(second)
    claimed = "All 2 replicas are healthy" in logs
    check(state == "failed" and sites._ids(running) == old_ids and not claimed,
          f"Deployment {state}, log says both healthy {claimed}, old replicas running {survivors}/2, "
          f"new replica one {one}, two {two}")


def test_PRSJ_42(bench, git_http, tmp_path):
    """Run a pre-deployment command once when a Git build uses build secrets."""
    repo = apps.publish(git_http, tmp_path, {"Dockerfile": apps.dockerfile(), "index.html": "first"})
    app = apps.register(bench, repo, **builds.health(8080))
    apps.save(bench, app, use_build_secrets=True)
    releases.storage(bench, app)
    _first(bench, app)
    old = releases.live_release(bench, app)
    page = _page(old)
    check(page == "first", f"First deployment finished, HTTP page {page}")
    # A once-per-release backup directory. A repeat fails because it already exists.
    apps.save(bench, app, pre_deployment_command=(
        "printf x >> /release-data/attempts && mkdir /release-data/before-second"))
    repo.publish({"index.html": "second"})
    state, logs = _end(bench, queue(bench, app))
    bench.step = "Count attempts in the shared volume and read the live page"
    live = releases.live_release(bench, app)
    attempts = len(builds.file_text(live, "/release-data/attempts") or "")
    page = _page(live)
    runs = logs.count("Executing pre-deployment command")
    check(attempts == 1 and state == "finished" and page == "second",
          f"One deployment, pre-command attempts {attempts}, log announcements {runs}, "
          f"deployment {state}, original container running {old['Id'] == live['Id']}, HTTP page {page}")


def _marker(container):
    value = releases.in_container(container, "sh", "-c",
                                  "if test -f /tmp/post-ran; then echo present; else echo absent; fi")
    return value if value in ("present", "absent") else "unreadable"


def test_PRSJ_43(bench, git_http, tmp_path):
    """Keep a worker's post-deployment command off the web container after removing the worker."""
    repo = apps.publish(git_http, tmp_path, {
        compose.COMPOSE: "services:\n" + compose.web() + compose.web(service="worker"),
    })
    app = compose.register(bench, repo)
    apps.save(bench, app, post_deployment_command_container="worker",
              post_deployment_command="touch /tmp/post-ran")
    _first(bench, app)
    worker = compose.part(bench, app, "worker")
    web = compose.part(bench, app)
    before = _marker(worker), _marker(web)
    check(before == ("present", "absent"), f"First post-command marker on worker {before[0]}, web {before[1]}")
    bench.step = "Remove the worker from Git and leave the post command assigned to it"
    repo.publish({compose.COMPOSE: "services:\n" + compose.web("    environment: {VERSION: second}\n")})
    state, _ = _end(bench, queue(bench, app))
    current = compose.part(bench, app)
    marker = _marker(current)
    target = bench.api("GET", "applications/" + app).get("post_deployment_command_container") == "worker"
    removed = inspect(worker["Id"]) is None
    updated = compose.read_env(current, "VERSION") == "second"
    check(marker == "absent" and (state == "failed" or (updated and removed)),
          f"Deployment {state}, worker removed {removed}, saved target still worker {target}, "
          f"second web release {updated}, worker command marker on web {marker}")


def test_PRSJ_44(bench, git_http, tmp_path):
    """Restart with the original build after a registry push failed and the user undid the edit."""
    # This registry belongs to this case alone. Its address stays the same across the outage.
    registry = name()
    repository = "localhost:18574/" + name()

    def ready():
        try:
            return httpx.get("http://127.0.0.1:18574/v2/", timeout=2, trust_env=False).status_code == 200
        except httpx.TransportError:
            return False

    extra = 'ARG PAGE_THEME\nRUN printf "%s" "$PAGE_THEME" > /srv/index.html\n'
    repo = apps.publish(git_http, tmp_path, {"Dockerfile": apps.dockerfile(extra=extra), "index.html": "first"})
    app = apps.register(bench, repo, **builds.health(8080))
    apps.save(bench, app, docker_registry_image_name=repository, use_build_secrets=False)
    route = "applications/" + app
    builds.variable(bench, route, "PAGE_THEME", "blue")

    def theme(value):
        bench.api("PATCH", route + "/envs", 201,
                  dict(key="PAGE_THEME", value=value, is_buildtime=True, is_runtime=False))

    bench.step = "Start a dedicated registry on the disposable runner"
    docker_checked("The test registry did not start", "run", "-d", "--name", registry,
                   "-p", "127.0.0.1:18574:5000", "registry:2.8.3")
    try:
        wait(ready, "the local registry to start", 15)
        _first(bench, app)
        old = releases.live_release(bench, app)
        page = _page(old)
        check(page == "blue", f"First deployment finished, HTTP page {page}")
        bench.step = "Change the build variable and deploy the same commit during a registry outage"
        theme("red")
        docker_checked("Could not stop the test registry", "stop", registry)
        state, logs = _end(bench, queue(bench, app))
        refused = "Failed to push image to docker registry" in logs
        before = _page(inspect(old["Id"]))
        check(state == "failed" and refused and before == "blue",
              f"Deployment {state}, push failure logged {refused}, original container HTTP page {before}")
        tag = repository + ":" + compose.git("-C", repo.checkout, "rev-parse", "HEAD")
        candidate = docker_checked("Could not read the local commit tag", "image", "ls", "--no-trunc", "-q", tag)

        bench.step = "Restore the registry, undo the build variable change and restart"
        docker_checked("Could not restart the test registry", "start", registry)
        wait(ready, "the registry to return", 15)
        theme("blue")
        state, logs = _end(bench, queue(bench, app, restart=True))
        live = releases.live_release(bench, app)
        after = _page(live)
        skipped = "Build step skipped" in logs
        reused = candidate != old["Image"] and live["Image"] == candidate
        check(state == "finished" and after == "blue" and live["Id"] != old["Id"],
              f"Push failed, HTTP page {before}. Restored blue, restart {state}, build skipped {skipped}, "
              f"new container {live['Id'] != old['Id']}, runs failed build {reused}, HTTP page {after}")
    finally:
        docker_checked("Could not remove the test registry", "rm", "-f", registry)


def test_PRSJ_45(bench):
    """Show a failed post-deployment command in the deployment log even when it prints nothing."""
    route = builds.inline(bench, DOCKERFILE)
    app = route.split("/")[1]

    def failed_command(output):
        # Leave proof of execution inside this container. Only the control writes to stdout.
        command = "touch /tmp/post-ran && " + ("echo control && " if output else "") + "exit 7"
        apps.save(bench, app, post_deployment_command=command)
        state, logs = _end(bench, queue(bench, app))
        live = releases.live_release(bench, app)
        marker = _marker(live)
        started = "Executing post-deployment command" in logs
        check(marker == "present" and started,
              f"Deployment {state}, post-command marker {marker}, command start logged {started}")
        warned = "Post-deployment command failed" in logs or "exit code 7" in logs
        return live["Id"], state, warned

    first, control, printed = failed_command(True)
    second, state, silent = failed_command(False)
    bench.step = "Compare two completed post commands with exit code 7"
    check(first != second and printed and silent,
          f"Both commands ran and exited 7. With output {control}, failure logged {printed}. "
          f"Silent {state}, failure logged {silent}, different containers {first != second}")
