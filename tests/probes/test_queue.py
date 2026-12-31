"""The deployment queue: replace, cancel, delete and stop while deployments wait or run."""
import subprocess
from contextlib import contextmanager

import httpx

from ..bench import check, docker, name, wait
from ..deployment import DOCKERFILE, create, queue, wait_for_deployment, wait_until_active
from ..running import host

ACTIVE = ("queued", "in_progress")


def _app(bench, seconds=0):
    """Create a Dockerfile application whose build takes at least the given time."""
    host(bench)
    text = DOCKERFILE + (f"\nRUN sleep {seconds} && echo {name()}\n" if seconds else "")
    return create(bench, dockerfile=text)[1]


def _status(bench, uuid):
    return bench.api("GET", "deployments/" + uuid)["status"]


@contextmanager
def _one_build(bench):
    """Allow one build on the server. Cancel the listed deployments at the end and set the old limit again."""
    host(bench)
    route = "servers/" + bench.server
    before = bench.api("GET", route)["settings"]["concurrent_builds"]
    bench.step = "Allow one build at a time"
    bench.api("PATCH", route, 201, {"concurrent_builds": 1})
    started = []
    try:
        yield started
    finally:
        for uuid in started:
            bench.http.post(f"deployments/{uuid}/cancel", json={})  # A finished one refuses this.
        bench.api("PATCH", route, 201, {"concurrent_builds": before})


def _held(bench, started, seconds=40):
    """Occupy the only build slot with a slow deployment of its own application."""
    app = _app(bench, seconds)
    uuid = queue(bench, app)
    started.append(uuid)
    wait_until_active(bench, uuid)
    return app, uuid


def _queued(bench, started, app):
    uuid = queue(bench, app)
    started.append(uuid)
    check(_status(bench, uuid) == "queued", "The deployment did not wait for the busy server")
    return uuid


def _force(bench, app, **fields):
    reply = bench.api("POST", "deploy", 200, dict(uuid=app, force=True, **fields))
    uuid = reply["deployments"][0].get("deployment_uuid")
    check(uuid, "No deployment UUID")
    return uuid


def test_PRQU_01(bench):
    """Queue a deployment that is requested while a restart of the application waits."""
    app = _app(bench)
    with _one_build(bench) as started:
        _held(bench, started)
        restart = queue(bench, app, restart=True)
        started.append(restart)
        bench.step = "Request a deployment behind the restart"
        deployment = queue(bench, app)
        started.append(deployment)
        check(deployment != restart, "The deployment request was answered with the queued restart")


def test_PRQU_02(bench):
    """Deploy an application once when two tags of one request name it."""
    app = _app(bench)
    tags = [name(), name()]
    for tag in tags:
        bench.step = "Tag the application"
        reply = bench.http.post(f"applications/{app}/tags", json={"tag_name": tag})
        check(reply.status_code in (200, 201), f"Adding a tag got HTTP {reply.status_code}")
    with _one_build(bench) as started:
        _held(bench, started)
        bench.step = "Force a deployment of both tags"
        reply = bench.api("POST", "deploy", 200, {"tag": ",".join(tags), "force": True})
        found = {row["deployment_uuid"] for row in reply.get("details", []) if row.get("resource_uuid") == app}
        started.extend(found)
        check(len(found) == 1, f"One request made {len(found)} deployments of the application")


def test_PRQU_03(bench):
    """Replace a running build with a newer deployment and remove its helper container."""
    app = _app(bench, 30)
    old = queue(bench, app)
    wait_until_active(bench, old)
    bench.step = "Deploy again and cancel the running build"
    new = _force(bench, app, cancel_previous="building")
    check(new != old, "The request returned the old deployment")
    wait_for_deployment(bench, new)
    check(_status(bench, old) == "cancelled-by-user", "The replaced build was not cancelled")
    bench.step = "Wait for the removal of the old helper container"
    wait(lambda: not docker("ps", "-aq", "--filter", "name=" + old), "no helper of the replaced build", 60)


def test_PRQU_04(bench):
    """Replace only the queued deployment and let the running one finish."""
    with _one_build(bench) as started:
        app, running = _held(bench, started, 30)
        waiting = _force(bench, app)
        started.append(waiting)
        bench.step = "Deploy again and cancel the queued deployment"
        newest = _force(bench, app, cancel_previous="queued")
        started.append(newest)
        check(_status(bench, waiting) == "cancelled-by-user", "The queued deployment was not replaced")
        wait_for_deployment(bench, running)
        wait_for_deployment(bench, newest)


def test_PRQU_05(bench):
    """Start the queued deployment of another application when a running one is cancelled."""
    other = _app(bench)
    with _one_build(bench) as started:
        _, running = _held(bench, started, 90)
        waiting = _queued(bench, started, other)
        bench.step = "Cancel the running deployment"
        bench.api("POST", f"deployments/{running}/cancel", 200, {})
        wait_for_deployment(bench, waiting)


def test_PRQU_06(bench):
    """Start the queued deployment of another application when a deploying application is deleted."""
    other = _app(bench)
    with _one_build(bench) as started:
        app, _ = _held(bench, started, 90)
        waiting = _queued(bench, started, other)
        bench.step = "Delete the application that deploys"
        bench.api("DELETE", "applications/" + app, 200)
        wait_for_deployment(bench, waiting)


def test_PRQU_07(bench):
    """Start queued deployments of different applications in the order of their requests."""
    first, second = _app(bench, 10), _app(bench, 10)
    with _one_build(bench) as started:
        _held(bench, started, 20)
        older = _queued(bench, started, first)
        newer = _queued(bench, started, second)
        bench.step = "Wait for the newer deployment to start"
        wait(lambda: _status(bench, newer) != "queued", "the start of the newer deployment", 180)
        state = _status(bench, older)
        check(state == "finished", f"The newer deployment started while the older one was {state}")
        wait_for_deployment(bench, newer)


def test_PRQU_08(bench):
    """Keep an application stopped when it is stopped while its next deployment waits."""
    app = _app(bench)
    wait_for_deployment(bench, queue(bench, app))
    with _one_build(bench) as started:
        _, blocker = _held(bench, started)
        waiting = _queued(bench, started, app)
        bench.step = "Stop the application"
        reply = bench.http.post(f"applications/{app}/stop", json={})
        check(reply.status_code == 200, f"The stop got HTTP {reply.status_code}")
        wait(lambda: not docker("ps", "-q", "--filter", f"name=^/{app}-"), "a stopped application", 60)
        wait_for_deployment(bench, blocker)
        bench.step = "Wait for the end of the queued deployment"
        wait(lambda: _status(bench, waiting) not in ACTIVE, "the end of the queued deployment", 120)
        check(not docker("ps", "-q", "--filter", f"name=^/{app}-"), "The stopped application runs again")


def test_PRQU_09(bench):
    """End every deployment when Coolify restarts during a build and deploy again afterwards."""
    other = _app(bench)
    with _one_build(bench) as started:
        _, running = _held(bench, started)
        waiting = _queued(bench, started, other)
        bench.step = "Restart the Coolify container"
        subprocess.run(["docker", "restart", "coolify"], check=True, capture_output=True, timeout=120)

        def answers():
            try:
                return bench.http.get("version").status_code == 200
            except httpx.HTTPError:
                return False

        wait(answers, "the API after the restart", 150)
        bench.step = "Wait for the end of both old deployments"
        wait(lambda: all(_status(bench, uuid) not in ACTIVE for uuid in (running, waiting)),
             "a final state of both deployments", 150)
        wait_for_deployment(bench, queue(bench, other))
