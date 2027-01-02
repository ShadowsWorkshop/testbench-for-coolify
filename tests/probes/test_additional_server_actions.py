"""Compare actions on a single destination with actions on the whole application."""

import json
import time
from datetime import datetime, timezone

from ..bench import check, docker, name, wait
from ..deployment import queue, set_marker
from . import test_additional_servers as multi
from . import test_build_server as build
from . import test_builds as builds
from . import test_second_server as second
from . import test_switches as apps
from .test_additional_servers import additional  # noqa: F401 (fixture)
from .test_build_server import _limit, builder, repository_host  # noqa: F401 (fixtures, 105 s limit)
from .test_status import NGINX, _app, _deployment, _location, _status, _uuid


def _both(bench, destination, **settings):
    app = _app(bench, _location(bench), **settings)
    multi._attach(bench, app, destination)
    states = multi._result(bench, app, queue(bench, _uuid(app)))
    check(states == multi.FINISHED, f"Control failed. Main deployment {states[0]}, additional {states[1]}")
    _status(bench, app, "running", 18)
    return app


def _single(bench, server, **settings):
    app = _app(bench, second._where(bench, server), **settings)
    _deployment(bench, app)
    _status(bench, app, "running", 18)
    return app


def _restart_state(container):
    result = second._inside("inspect", "-f", "{{.State.Status}} {{.RestartCount}}", container)
    state, count = result.split()
    return state if state in ("running", "restarting", "exited") else "other", int(count)


def test_PRPJ_15(bench, additional, builder):
    """Enforce Max restart count when the application process fails on the additional server."""
    # PHP GetContainersStatus.php:83-96,190-196,498-553 and Go containerstatus/inspect.go:108-123,
    # 177-186,232-249. The separate multi-server check saves status but skips restart tracking.
    control = _single(bench, builder, max_restart_count=1)
    app = _both(bench, additional, max_restart_count=1)
    primary = second._one(docker, app)
    single, copy = (second._one(second._inside, route) for route in (control, app))
    bench.step = "Check the same restart policy and limit on the two sites on the second host"
    policies = set()
    for route, container in ((control, single), (app, copy)):
        policy = second._inside("inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", container)
        policies.add(policy)
        check(policy in ("always", "unless-stopped") and _restart_state(container) == ("running", 0)
              and bench.api("GET", route)["max_restart_count"] == 1,
              "Control failed. A site did not start cleanly with a restart limit of one")
    check(len(policies) == 1, "Control failed. The Docker restart policies differ")

    # Let Docker arm its restart policy. Only the processes exit, without a Coolify stop.
    start = second._inside("inspect", "-f", "{{.State.StartedAt}}", copy)
    age = datetime.now(timezone.utc) - datetime.fromisoformat(start.replace("Z", "+00:00"))
    time.sleep(max(0, 10 - age.total_seconds()))
    bench.step = "Let both web processes exit once on the same server"
    for container in (copy, single):
        second._inside("exec", container, "nginx", "-s", "quit")
    wait(lambda: all(_restart_state(cid)[1] >= 1 for cid in (copy, single)), "both automatic restarts", 12)
    # A successful deployment requests a status check on this host immediately.
    _single(bench, builder)
    bench.step = "Compare the restart limit on the same host with and without a second destination"
    wait(lambda: _restart_state(single)[0] == "exited" and bench.api("GET", control)["restart_limit_reached"],
         "Coolify to stop the single-server control at its limit", 22)
    deadline = time.monotonic() + 6
    wait(lambda: _restart_state(copy)[0] == "exited" or time.monotonic() >= deadline,
         "the same stop on the additional server", 10)
    state, restarts = _restart_state(copy)
    row = bench.api("GET", app)
    saved = int(row.get("restart_count") or 0)
    limited = bool(row.get("restart_limit_reached"))
    main_up = primary in second._app_ids(docker, app)
    status = row["status"].split(":")[0]
    if status not in ("running", "exited", "degraded", "restarting", "starting"):
        status = "other"
    check(state == "exited" and limited,
          f"Actual. Limit 1 stopped the control. Additional container {state} after {restarts} restarts, "
          f"Coolify shows {status}, count {saved}, limit reached {limited}, main container running {main_up}")


def _stop_checks(bench):
    # Stop alerts have a two-minute confirmation delay. Check the scheduled
    # confirmation jobs without changing the clock or reading job arguments.
    job = "NotifyResourceStoppedJob"
    if not bench.php:
        rows = bench.api("GET", "workers")["delayed_jobs"] or []
        return {row["id"] for row in rows if row["class"].split("\\")[-1] == job}

    def redis(*args):
        return docker("exec", "coolify-redis", "redis-cli", "--raw", *args)

    ids = set()
    for key in redis("--scan", "--pattern", "*queues:high:delayed").splitlines():
        for line in redis("ZRANGE", key, "0", "-1").splitlines():
            row = json.loads(line)
            if row.get("data", {}).get("commandName", "").split("\\")[-1] == job:
                ids.add(row["uuid"])
    return ids


def test_PRPJ_16(bench, additional):
    """Queue the outage notification when both copies of a running site stop unexpectedly."""
    # PHP GetContainersStatus.php:83-96,129,566 and Go containerstatus/inspect.go:108-128,208.
    # Only the applications without additional servers enter the list of previously running sites.
    control = _single(bench, bench.server)
    before = _stop_checks(bench)
    bench.step = "Stop the single-server control outside Coolify"
    docker("stop", "-t", "3", second._one(docker, control))
    # Each new deployment requests a status check. Keep the outages
    # separate so each new confirmation belongs to just one site.
    app = _both(bench, additional)
    _status(bench, control, "exited", 15)
    single = wait(lambda: _stop_checks(bench) - before, "the control outage confirmation job", 8)
    check(len(single) == 1, "Control failed. The single outage did not produce exactly one confirmation")

    copies = [second._one(engine, app) for engine in multi.HOSTS]
    before = _stop_checks(bench)
    bench.step = "Stop both copies outside Coolify without issuing an application stop"
    for engine, container in zip(multi.HOSTS, copies):
        engine("stop", "-t", "3", container)
    _single(bench, bench.server)
    _status(bench, app, "exited", 15)
    check(all(not second._app_ids(engine, app) for engine in multi.HOSTS),
          "Control failed. A copy of the two-server site is still running")
    bench.step = "Compare the two outage checks before the notification delay ends"
    deadline = time.monotonic() + 6
    wait(lambda: _stop_checks(bench) - before or time.monotonic() >= deadline,
         "the outage check after Coolify saved the status", 10)
    count = len(_stop_checks(bench) - before)
    check(count == 1, "Actual. Both sites show exited. Outage confirmations queued for the single-server "
          f"site 1, for the two-server site {count}. No copies are running")


THEMES = {"blue": "original", "green": "edited"}


def _shop(bench, destination, repository_host, tmp_path):
    # The page is part of the image. Replacing a runtime variable cannot change it.
    source = (f"FROM {NGINX}\nARG SHOP_THEME\n"
              'RUN printf "%s" "$SHOP_THEME" > /usr/share/nginx/html/index.html\n')
    repo = apps.publish(repository_host, tmp_path, {"Dockerfile": source})
    app, image = build._git_app(bench, repo, dedicated=False)
    builds.save(bench, app, use_build_secrets=False)
    builds.variable(bench, app, "SHOP_THEME", "blue")
    multi._attach(bench, app, destination)
    multi._compare(bench, app, queue(bench, _uuid(app)), THEMES, ("original",), control=True)
    return app, image


def _edit_theme(bench, app):
    bench.step = "Edit the build variable without changing the Git commit"
    bench.api("PATCH", app + "/envs", 201,
              dict(key="SHOP_THEME", value="green", is_buildtime=True, is_runtime=False))


def _check_theme(bench, app):
    parent = queue(bench, _uuid(app))
    states = multi._result(bench, app, parent)
    bench.step = "Read both pages after the full deployment and check whether the main server built the image"
    logs = bench.api("GET", "deployments/" + parent).get("logs") or ""
    skipped = "build step skipped" in str(logs).lower()
    main, other = (multi._read(engine, app, THEMES) for engine in multi.HOSTS)
    check(states == multi.FINISHED and main == other == "edited",
          f"Actual. Main {states[0]}, HTTP page {main}. Additional {states[1]}, HTTP page {other}. "
          f"Main reported build skipped {skipped}. Expected the edited theme on both sites")


def test_PRPJ_17(bench, additional, repository_host, tmp_path):
    """Build a pending change on the next full deployment after deploying to the additional server alone."""
    # PHP ApplicationDeploymentJob.php:2373-2395,8392-8405 and Application.php:1878-1880,2136-2144.
    # Go deploy/packs.go:261-288, deploy/lifecycle.go:395-415 and application/snapshot.go:581-609.
    # The copy only pulls an image, but its success records the build settings for the whole application.
    app, _ = _shop(bench, additional, repository_host, tmp_path)
    main = second._one(docker, app)
    other = second._one(second._inside, app)
    _edit_theme(bench, app)
    second._deploy_copy(bench, app + "/destinations/" + additional)
    check(second._one(docker, app) == main and second._one(second._inside, app) != other,
          "Control failed. The deployment did not replace just the additional container")
    _check_theme(bench, app)


def test_PRPJ_18(bench, additional):
    """Apply a full deployment requested while a deployment to just the additional server is running."""
    # PHP bootstrap/helpers/applications.php:87-103,124 and Go deployqueue/queue.go:340-349.
    # Both requests deploy the same settings. They differ only in which servers must receive them.
    app = _app(bench, _location(bench))
    original, edited = name(), name()
    values = {original: "original", edited: "edited"}
    bench.api("POST", app + "/envs", 201, dict(key="TEST_MARKER", value=original, is_runtime=True, is_buildtime=False))
    multi._attach(bench, app, additional)
    multi._compare(bench, app, queue(bench, _uuid(app)), values, ("original",), path=None, control=True)
    primary = second._one(docker, app)
    set_marker(bench, _uuid(app), edited)
    bench.step = "Deploy the saved setting to the additional server and then request both servers"
    target = app + "/destinations/" + additional + "/deploy"
    one = bench.api("POST", target, 200, {})["deployment_uuid"]
    current = bench.api("GET", "deployments/" + one)
    check(current["only_this_server"] and current["status"] in ("queued", "in_progress"),
          "Control failed. The deployment to the additional server was not active")
    both = queue(bench, _uuid(app))
    second._finish(bench, one)
    if both != one:
        multi._compare(bench, app, both, values, ("edited",), path=None)
        return
    bench.step = "Compare the running values after both requests returned the same deployment"
    main, other = (multi._read(engine, app, values, path=None) for engine in multi.HOSTS)
    unchanged = primary in second._app_ids(docker, app)
    check(main == other == "edited",
          "Actual. The full request returned the additional server's deployment. It finished. "
          f"Main setting {main}, additional setting {other}, original main container running {unchanged}")


def test_PRPJ_19(bench, additional, repository_host, tmp_path):
    """Keep the edited build output when switching back to the first registry image name."""
    # PHP ApplicationConfigurationSnapshot.php:192, ApplicationDeploymentJob.php:2391-2404,2531-2548.
    # Go application/fields.go:43-45, application/snapshot.go:133 and deploy/packs.go:270-288,325-335.
    # A change of repository only needs a redeploy. Its old commit tag can contain a different build.
    app, original_image = _shop(bench, additional, repository_host, tmp_path)
    original = docker("inspect", "-f", "{{.Image}}", second._one(docker, app))
    _edit_theme(bench, app)
    builds.save(bench, app, docker_registry_image_name="localhost:18500/" + name())
    multi._compare(bench, app, queue(bench, _uuid(app)), THEMES, ("edited",), control=True)
    check(docker("inspect", "-f", "{{.Image}}", second._one(docker, app)) != original,
          "Control failed. The new image name and theme did not produce a different release")
    builds.save(bench, app, docker_registry_image_name=original_image)
    _check_theme(bench, app)
