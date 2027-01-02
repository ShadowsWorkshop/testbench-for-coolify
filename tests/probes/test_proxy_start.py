"""Check that proxy start and restart requests leave one working proxy."""

from datetime import datetime, timezone
from time import monotonic, sleep, time

import httpx

from ..bench import CheckFailed, check, name, wait
from ..deployment import queue
from ..running import _proxy_activities, _proxy_activity_trace, _proxy_reason, host, inspect
from .test_applications import _app
from .test_builds import docker_checked
from .test_running_releases import release_ids

# Go: API and dashboard restart queue RestartProxyJob (handlers/api/servers/proxy.go:243,
# handlers/web/servers/layout_actions.go:99-103). Its overlap lock ends after queuing CoolifyTask
# (internal/jobs/ops/proxy.go:20-31, internal/proxy/restart.go:144-153, internal/activity/activity.go:105-116).
# Validation queues StartProxy (internal/jobs/servers/validate.go:159-170). Startup does the same
# (internal/operator/seed.go:171-182). The dashboard can call Start directly
# (handlers/web/servers/layout_actions.go:60-74). A type change queues StartProxy
# (internal/servers/servers.go:33-38); saving the Compose configuration alone does not start it
# (handlers/api/servers/proxy.go:205-227). Status checks consult the transition flag before
# attempting recovery (internal/jobs/servers/check.go:55-62,89-94; push.go:53-62).
#
# PHP: API and dashboard restart queue RestartProxyJob (ServerProxyController.php:483,
# Livewire/Server/Navbar.php:103-110). Its middleware protects the job, not the later
# remote_process activity (app/Jobs/RestartProxyJob.php:31-34,57-72).
# ValidateAndInstallServerJob.php:182-189 and ProductionSeeder.php:132-145 dispatch StartProxy.
# The dashboard calls StartProxy directly (Livewire/Server/Navbar.php:135-139); changing proxy
# type also starts it (app/Models/Server.php:3179-3181). Saving the configuration asks the user
# to restart (resources/views/components/proxy-configuration-warning.blade.php:20-26).
# ServerCheckJob.php:85-98 and PushServerUpdateJob.php:864-868 check the transition flag.

ACTIVE = ("queued", "pending", "in_progress")


def _remaining(deadline, maximum):
    return max(0, min(deadline - monotonic(), maximum))


def _saved(bench, route):
    value = bench.api("GET", route).get("status")
    return value if value in ("starting", "restarting", "running", "exited", "error") else "unknown"


def _site_answers(client, hostname, marker):
    try:
        reply = client.get("http://127.0.0.1/fixture-proxy-probe", headers={"Host": hostname})
    except httpx.TransportError:
        return False
    return reply.status_code == 200 and reply.text == marker


def _fixture(bench, deadline):
    server = "servers/" + host(bench)
    route = server + "/proxy"
    site = _app(bench, docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine",
                ports_exposes="80")
    app = site.split("/")[1]
    hostname, marker = name() + ".example.test", name()
    bench.api("PATCH", site, 200, {
        "domains": "http://" + hostname, "is_force_https_enabled": False, "health_check_enabled": False,
    })
    proxy_type = (bench.api("GET", route).get("proxy_type") or "").upper()
    if proxy_type != "TRAEFIK":
        bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
    elif not (row := inspect("coolify-proxy")) or not row["State"]["Running"]:
        bench.api("POST", route + "/restart", 200, {})

    deployment = queue(bench, app)
    bench.step = "Deploy the website used to check proxy recovery"

    def deployed():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        check(status == "finished" or status in ACTIVE, "The fixture website did not deploy")
        if status != "finished":
            return False
        ids = release_ids(app)
        return ids[0] if len(ids) == 1 else False

    container = wait(deployed, "the running fixture website", _remaining(deadline, 32))
    docker_checked("Could not write the fixture website marker", "exec", container, "sh", "-c",
                   'printf %s "$1" > /usr/share/nginx/html/fixture-proxy-probe', "sh", marker)
    bench.step = "Verify the original website and saved proxy status"
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        def initial():
            row = inspect("coolify-proxy")
            return (row if row and row["State"]["Running"] and _saved(bench, route) == "running"
                    and _site_answers(client, hostname, marker) else None)

        before = wait(initial, "the website to answer through the original proxy", _remaining(deadline, 14))
    return server, route, hostname, marker, before["Id"]


def _recent_activities(requested):
    rows = _proxy_activities() or []
    recent = []
    for row in rows:
        try:
            created = datetime.fromisoformat(row[2])
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
            if created.timestamp() >= int(requested):
                recent.append(row)
        except (TypeError, ValueError):
            continue
    return recent


def _check_recovery(bench, route, hostname, marker, previous, requested, deadline):
    bench.step = "Verify one replacement proxy, matching saved status, and website recovery"
    end = monotonic() + _remaining(deadline, 60)
    observed = "missing"
    saved = "unknown"
    ready = None
    ready_since = None
    answers = False
    with httpx.Client(timeout=1.0, trust_env=False) as client:
        while True:
            row = inspect("coolify-proxy")
            saved = _saved(bench, route)
            answers = _site_answers(client, hostname, marker)
            observed = (row or {}).get("State", {}).get("Status", "missing")
            if row and row["Id"] != previous and observed == saved == "running" and answers:
                # Docker enforces uniqueness for an exact name. The stable window catches a late second stop.
                if ready != row["Id"]:
                    ready, ready_since = row["Id"], monotonic()
                elif monotonic() - ready_since >= 5:
                    return
            else:
                ready, ready_since = None, None
            remaining = end - monotonic()
            if remaining <= 0:
                break
            sleep(min(0.35, remaining))

    rows = _recent_activities(requested)
    reasons = sorted({_proxy_reason(description) for description, _, _ in rows})
    report = ", ".join(reasons) or "no recent activity"
    if observed not in ("missing", "running", "exited", "created", "restarting", "dead", "paused", "removing"):
        observed = "unknown"
    raise CheckFailed(f"Proxy recovery failed. Docker {observed}, saved {saved}, website "
                      f"{'answers' if answers else 'unavailable'}. {report}. "
                      f"{_proxy_activity_trace(rows, requested)}.")


def _request_during(bench, route, target, deadline):
    end = monotonic() + _remaining(deadline, 17)
    while monotonic() < end:
        if _saved(bench, route) == target:
            return
        sleep(0.2)
    raise CheckFailed(f"The first operation did not expose a {target} window for the second request")


def test_PRPH_03(bench):
    """Restore the website and saved running status after one proxy restart."""
    deadline = monotonic() + 94
    _, route, hostname, marker, previous = _fixture(bench, deadline)
    bench.step = "Request one proxy restart"
    requested = time()
    bench.api("POST", route + "/restart", 200, {})
    _check_recovery(bench, route, hostname, marker, previous, requested, deadline)


def test_PRPH_04(bench):
    """Restore the website when a second proxy restart is requested during the first."""
    deadline = monotonic() + 94
    _, route, hostname, marker, previous = _fixture(bench, deadline)
    bench.step = "Request a second restart while the first restart is in progress"
    requested = time()
    bench.api("POST", route + "/restart", 200, {})
    _request_during(bench, route, "restarting", deadline)
    bench.api("POST", route + "/restart", 200, {})
    _check_recovery(bench, route, hostname, marker, previous, requested, deadline)


def test_PRPH_05(bench):
    """Restore the website when a restart overlaps the proxy start from server validation."""
    deadline = monotonic() + 94
    server, route, hostname, marker, previous = _fixture(bench, deadline)
    bench.step = "Simulate a stopped proxy and revalidate the fixture server"
    docker_checked("Could not stop the fixture proxy", "stop", "coolify-proxy")
    requested = time()
    bench.api("POST", server + "/validate", 201, {"install": True})
    _request_during(bench, route, "starting", deadline)
    bench.step = "Request a restart while the proxy is starting"
    bench.api("POST", route + "/restart", 200, {})
    _check_recovery(bench, route, hostname, marker, previous, requested, deadline)
