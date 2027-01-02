"""Run Coolify's own maintenance commands on a disposable runner.

Source locations use app/ on PHP v4.8.0-rc.2 and backend/internal/ on Go
origin/laravel-go unless a different root is shown.

89. Delete a service but keep its backup. If cleanup removes its parts
    first, the deletion worker misses the schedule. The next scheduler
    pass deletes S3 copies of a schedule with no volume and no local file.
    PHP Console/Kernel.php:76-80, Http/Controllers/Api/ServicesController.php:1123-1131,
    Console/Commands/CleanupStuckedResources.php:458-461, Models/ServiceApplication.php:90-93,
    Jobs/DeleteResourceJob.php:154-156,246-254, Jobs/ScheduledJobManager.php:616-620,
    Actions/Shared/DeleteScheduledVolumeBackup.php:43-46,77-101.
    Go scheduler/events.go:97, cleanup/stuck.go:30,96, composestore/hooks.go:172-178,
    jobs/misc/delete_rows.go:72-87, jobs/backups/manager_schedules.go:256-260,284-291,
    jobs/backups/delete_schedule.go:48, backupschedules/volume.go:488-499.

90-92. The daily history limit includes the last successful deployment.
    Restart needs that row to know which release is running.
    PHP Console/Kernel.php:121, Console/Commands/CleanupDatabase.php:29-31,47,
    Models/Application.php:1878-1881,2148-2165, bootstrap/helpers/applications.php:35-38.
    Go scheduler/events.go:120, cleanup/rows.go:57, deployqueue/restart.go:11-23,
    deployqueue/queue.go:95-105.
    90. Git branch tip. PHP Jobs/ApplicationDeploymentJob.php:1699-1701,4809-4826,4895-4899.
        Go deploy/git.go:104-119.
    91. Most recent upload. PHP Support/StaticSiteArchive.php:573,
        Jobs/ApplicationDeploymentJob.php:1932-1949. Go sitearchive/staging.go:364,
        deploy/static_archive.go:80-92.
    92. Configured image tag. PHP Jobs/ApplicationDeploymentJob.php:958-965.
        Go deploy/packs.go:102-111.

93. The startup command changes spaces inside an accepted tag. Deploy uses
    the exact tag name. PHP Console/Commands/Init.php:101, Console/Commands/CleanupNames.php:129,157-158,
    Http/Controllers/Api/Concerns/HandlesTagsApi.php:185-188, Http/Controllers/Api/DeployController.php:514-517,554.
    Go operator/boot.go:92, operator/cleanup.go:121-126,190, tags/tags.go:102-104,
    backend/handlers/api/deployments/deploy.go:166-170,209.
"""

from functools import wraps
import os
import signal
import subprocess
import time

import httpx

from .. import deployment
from ..bench import CheckFailed, check, docker, name, wait
from ..running import inspect, service
from . import test_release_features as archive
from . import test_running_releases as releases
from . import test_static_sites as sites
from . import test_storage_backups as s3
from . import test_switches as apps
from .test_builds import health
from .test_compose_apps import git_http  # noqa: F401 (fixture)
from .test_image_reports import fixture_registry, quoted, row_id, sql


class _Deadline(RuntimeError):
    pass


def _bounded(case):
    def expire(*_):
        signal.alarm(3)  # Allow the worker resume command during unwinding.
        raise _Deadline

    @wraps(case)
    def run(*args, **kwargs):
        check(os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted",
              "This case needs a disposable GitHub-hosted runner")
        previous = signal.signal(signal.SIGALRM, expire)
        try:
            signal.alarm(110)
            endpoint = os.getenv("DOCKER_HOST") or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
            check(endpoint == "unix:///var/run/docker.sock", "This case needs the runner's own Docker daemon")
            case(*args, **kwargs)
        except _Deadline:
            raise CheckFailed("The current step was still pending after 110 seconds") from None
        except (subprocess.SubprocessError, httpx.HTTPError):
            raise CheckFailed("The runner command or API request did not complete") from None
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    return run


def _command(bench, *args):
    cli = ("php", "artisan") if bench.php else ("coolify",)
    docker("exec", "coolify", *cli, *args)


def _has_order(bucket, filename):
    return (filename.lstrip("/") in s3._keys(bucket)
            and s3._members(s3._object(bucket, filename)).get("order") == b"order")


def _delete_service(bench, sweep):
    storage, bucket = s3._valid_storage(bench)
    route, (writer,) = service(bench, f"""services:
  writer:
    image: {s3.IDLE}
    init: true
    command: ["sleep", "86400"]
    volumes:
      - orders:/probe
volumes:
  orders:
""", "writer")
    docker("exec", writer["Id"], "sh", "-ec", "printf order > /probe/order")
    path = s3._volume(bench, route, "/probe")
    s3._volume_schedule(bench, path, storage, enabled=True, frequency="19 4 21 2 *", disable_local_backup=True)
    row = s3._volume_run(bench, path)
    filename = row["filename"]
    bench.step = "Check the only copy of the order in MinIO"
    check(_has_order(bucket, filename) and not s3._exists(filename), "Expected the order only in the S3 archive")
    # Success is visible before the worker finishes retention.
    execution = ("SELECT scheduled_volume_backup_id FROM scheduled_volume_backup_executions "
                 f"WHERE uuid={quoted(row['uuid'])} AND local_storage_deleted AND finished_at IS NOT NULL")
    schedule = wait(lambda: sql(execution), "a finished S3-only backup", 8)
    check(schedule.isdecimal(), "Coolify did not record removal of the local archive")
    schedules = f"SELECT count(*) FROM scheduled_volume_backups WHERE id={schedule}"
    check(sql(schedules + " AND enabled") == "1", "The service has no enabled backup schedule")
    services = f"SELECT count(*) FROM services WHERE uuid={quoted(route.split('/')[1])}"
    request = route + "?delete_volumes=true&delete_backups=false&docker_cleanup=false"
    if sweep:
        # Let the normal delete request wait as it would on a busy worker.
        bench.step = "Run daily cleanup while the service deletion is queued"
        check(signal.getitimer(signal.ITIMER_REAL)[0] > 38, "Too little time left to pause the worker safely")
        try:
            _command(bench, "horizon:pause")
            time.sleep(4)
            bench.api("DELETE", request)
            check(sql(services + " AND deleted_at IS NOT NULL") == "1" and sql(schedules) == "1",
                  "Service deletion did not wait in the queue with its schedule")
            _command(bench, "cleanup:stucked-resources")
        finally:
            _command(bench, "horizon:continue")
    else:
        bench.step = "Delete the service and keep its backup without daily cleanup"
        bench.api("DELETE", request)

    bench.step = "Wait for service deletion and run the next volume schedule check"
    wait(lambda: sql(services) == "0", "permanent removal of the service", 20)
    _command(bench, "scheduled:dispatch", "--type=volume-backups")
    # The scheduler queues archive removal. Read the object after the worker
    # removes the schedule, or report both observations if it stays behind.
    end = time.monotonic() + 18
    while sql(schedules) != "0" and time.monotonic() < end:
        time.sleep(0.5)
    return (bucket, filename), sql(schedules)


@_bounded
def test_PRSJ_89(bench):
    """Keep the only S3 backup when daily cleanup runs during service deletion."""
    control, left = _delete_service(bench, sweep=False)
    saved = _has_order(*control)
    check(saved and left == "0",
          f"Ordinary deletion, keep backups selected, readable S3 copies {int(saved)}, schedules left {left}")
    trial, left = _delete_service(bench, sweep=True)
    saved, kept = _has_order(*control), _has_order(*trial)
    check(saved and kept and left == "0",
          f"Keep backups selected, both services gone, readable S3 copies after ordinary deletion {int(saved)}, "
          f"with daily cleanup {int(kept)}, schedules left {left}")


def _history_cleanup(bench, app):
    # Simulate 61 days without a deploy. Preserve the ordering of all
    # releases and leave the runner clock, other apps and images alone.
    bench.step = "Age this application's finished deployments and run daily database cleanup"
    app_id = row_id("applications", app)
    where = f"application_id='{app_id}' AND pull_request_id=0 AND status='finished'"
    count = f"SELECT count(*) FROM application_deployment_queues WHERE {where}"
    before = int(sql(count))
    check(before >= 2, "The successful deployment and control restart are missing from history")

    def older(column):
        if os.environ["DATABASE"] == "sqlite":
            return f"{column}=datetime({column}, '-61 days')"
        return f"{column}={column} - INTERVAL '61 days'"

    changes = ", ".join(older(field) for field in ("created_at", "updated_at", "finished_at"))
    sql(f"UPDATE application_deployment_queues SET {changes} WHERE {where}")
    limit = ("datetime('now', '-60 days')" if os.environ["DATABASE"] == "sqlite"
             else "CURRENT_TIMESTAMP - INTERVAL '60 days'")
    check(int(sql(f"{count} AND created_at < {limit}")) == before, "The test history did not reach the daily limit")
    _command(bench, "cleanup:database", "--yes")
    return f"finished deployments {before} before cleanup and {int(sql(count))} after"


def _page(app, expected, other, other_label, uploaded):
    if uploaded:
        reply = archive._get(app, "/")
    else:
        rows = sites._rows(app)
        if len(rows) != 1:
            return f"{len(rows)} running containers"
        reply = sites._direct(rows[0], "/")
    if reply is None:
        return "no reply from a single site"
    if reply.status_code != 200:
        return f"HTTP {reply.status_code}"
    return {expected: "original release", other: other_label}.get(reply.text, "unexpected page")


def _check_restart(bench, app, expected, other, other_label, *, uploaded=False):
    def page():
        return _page(app, expected, other, other_label, uploaded)

    for cleanup in (False, True):
        history = _history_cleanup(bench, app) if cleanup else "control without cleanup"
        bench.step = "Verify the running release before Restart"
        seen = page()
        check(seen == "original release", f"Before Restart, {history}, site shows {seen}")
        job = deployment.queue(bench, app, restart=True)
        bench.step = "Check the result of Restart and the page that users receive"

        def terminal():
            state = releases.status(bench, job)
            if state not in ("queued", "in_progress"):
                return state if state in ("finished", "failed", "cancelled") else "other"

        state = wait(terminal, "a completed restart", 40)
        end = time.monotonic() + 7
        seen = page()
        while seen not in ("original release", other_label) and time.monotonic() < end:
            time.sleep(0.5)
            seen = page()
        check(state == "finished" and seen == "original release",
              f"Restart {state}, {history}, site shows {seen}, expected the original release")
        if not cleanup:
            # The worker still writes configuration after publishing its result.
            wait(lambda: not (inspect(job) or {}).get("State", {}).get("Running"),
                 "the control restart's helper to stop", 10)


@_bounded
def test_PRSJ_90(bench, git_http, tmp_path):
    """Restart a Git application after 61 days without publishing a new commit."""
    repo = apps.publish(git_http, tmp_path, {"Dockerfile": apps.dockerfile(), "index.html": "one"})
    app = apps.register(bench, repo, **health(8080))
    first = releases.deploy_release(bench, app)
    releases.serves_in_container(bench, first, "one")
    bench.step = "Push a second commit with automatic deployments off"
    repo.publish({"index.html": "two"})
    _check_restart(bench, app, "one", "two", "the undeployed commit")


def _rollback(bench, app, version):
    bench.step = "Roll back to the first release"
    job = bench.api("POST", f"applications/{app}/rollback", 200, {"commit": version})
    releases.completed(bench, job["deployment_uuid"])


@_bounded
def test_PRSJ_91(bench):
    """Keep an archive site's rollback when restarting after 61 days."""
    # The shared fixture skips Go when the first upload hits known draft 92.
    app, first = archive._site(bench, {"site/": "", "site/index.html": "one"})
    archive._serves(bench, app, "/", "one", "The first upload did not go live")
    releases.completed(bench, archive._publish(bench, app, {"site/": "", "site/index.html": "two"}))
    archive._serves(bench, app, "/", "two", "The second upload did not go live")
    _rollback(bench, app, first)
    archive._serves(bench, app, "/", "one", "Rollback did not restore the first upload")
    _check_restart(bench, app, "one", "two", "the rejected upload", uploaded=True)


@_bounded
def test_PRSJ_92(bench):
    """Keep a Docker image rollback when restarting after 61 days."""
    fixture_registry(bench)
    tag = releases.image_tag(bench, distinct=True)
    app, marker = releases.prepare(bench)
    first = releases.deploy_release(bench, app)
    releases.serves_in_container(bench, first, marker)
    releases.save(bench, app, docker_registry_image_tag=tag)
    second = releases.deploy_release(bench, app, previous=first["Id"])
    releases.serves_in_container(bench, second, "release-two-" + marker)
    _rollback(bench, app, "1")
    restored = releases.live_release(bench, app, previous=second["Id"])
    releases.serves_in_container(bench, restored, marker)
    _check_restart(bench, app, marker, "release-two-" + marker, "the rejected image tag")


@_bounded
def test_PRSJ_93(bench):
    """Deploy by the same saved tag before and after startup name cleanup."""
    app, marker = releases.prepare(bench, dockerfile=deployment.DOCKERFILE)
    route = f"applications/{app}/tags"
    tag = name() + "  release"
    bench.step = "Attach a lowercase tag with two spaces between words"
    bench.api("POST", route, 201, {"tag_name": tag})
    for cleanup in (False, True):
        if cleanup:
            bench.step = "Run the name cleanup that Coolify runs at startup"
            _command(bench, "cleanup:names", "--model=Tag")
        bench.step = "Deploy with the original tag spelling"
        names = {row["name"] for row in bench.api("GET", route)}
        reply = bench.http.post("deploy", json={"tag": tag})
        rows = (reply.json().get("details") or []) if reply.status_code == 200 else []
        targets = [row for row in rows if row.get("resource_uuid") == app and row.get("deployment_uuid")]
        phase = "After startup cleanup" if cleanup else "Before startup cleanup"
        check(tag in names and len(targets) == 1,
              f"{phase}, original tag present {int(tag in names)}, single-space tag present "
              f"{int(tag.replace('  ', ' ') in names)}, deploy HTTP {reply.status_code}, matching jobs {len(targets)}")
        releases.completed(bench, targets[0]["deployment_uuid"])
        releases.serves_in_container(bench, releases.live_release(bench, app), marker)
