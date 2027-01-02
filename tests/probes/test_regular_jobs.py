"""Scheduled work on the disposable runner. Save settings through the API.

Source roots are app/ on PHP and backend/internal/ on Go.

95, 96. The scheduler consumes a due minute based on the whole resource.
The worker can still run the export in the selected container.
PHP Jobs/ScheduledJobManager.php:506-513,745-755, Services/ScheduledJobDeliveryService.php:128-161,
Jobs/ScheduledTaskJob.php:164-193,207-214. Go jobs/backups/manager_schedules.go:171-200,
jobs/backups/manager.go:245-252, jobs/backups/task.go:208-221.

97, 98. The queue stores a reference. A worker can use a new command or
stop option for an old time when that action was never scheduled.
PHP Services/ScheduledJobDeliveryService.php:602-611, Jobs/ScheduledTaskJob.php:31,81-86,210,
Jobs/VolumeBackupJob.php:38,63,145-151. Go jobs/backups/task.go:71-87,226-233,
jobs/backups/volume_source.go:49-52, jobs/backups/volume.go:86-99,236-246.

99. The queued volume option and the current force option come from
different saves. Neither complete set of options allows deletion now.
PHP Jobs/ScheduledJobManager.php:790-799, Services/ScheduledJobDeliveryService.php:612-619,
Jobs/DockerCleanupJob.php:118-125,165-169, Actions/Server/CleanupDocker.php:210-211.
Go jobs/backups/manager.go:325-331, jobs/misc/docker_cleanup.go:297-310,355-358,438-440.
"""

from contextlib import contextmanager
from functools import wraps
import os
import signal
import subprocess
import time

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..running import host, inspect, service
from . import test_compose_apps as compose
from . import test_running_backups as files
from . import test_running_parts as parts
from . import test_schedules as schedules
from . import test_storage_backups as storage
from .test_compose_apps import git_http  # noqa: F401 (fixture)
from .test_image_reports import quoted, row_id, sql
from .test_status import NGINX


class _Deadline(RuntimeError):
    pass


def _bounded(case):
    def expire(*_):
        signal.alarm(3)  # Leave time for horizon:continue during unwinding.
        raise _Deadline

    @wraps(case)
    def run(*args, **kwargs):
        check(os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("RUNNER_ENVIRONMENT") == "github-hosted",
              "This case needs a disposable GitHub-hosted runner")
        previous = signal.signal(signal.SIGALRM, expire)
        try:
            signal.alarm(105)
            endpoint = os.getenv("DOCKER_HOST") or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
            check(endpoint == "unix:///var/run/docker.sock", "This case needs the runner's own Docker daemon")
            case(*args, **kwargs)
        except _Deadline:
            raise CheckFailed("The current step was still pending after 105 seconds") from None
        except (subprocess.SubprocessError, httpx.HTTPError):
            raise CheckFailed("The runner command or API request did not complete") from None
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    return run


def _command(bench, *args):
    cli = ("php", "artisan") if bench.php else ("coolify",)
    docker("exec", "coolify", *cli, *args)


@contextmanager
def _busy(bench):
    # Only hold the workers. The real dispatcher still decides which jobs are due.
    try:
        _command(bench, "horizon:pause")
        time.sleep(4)
        yield
    finally:
        _command(bench, "horizon:continue")


def _hourly(offset=0):
    # Both dispatchers catch up the previous ten minutes. Separate due
    # minutes let the same schedule run twice without changing any clocks.
    return f"{(time.gmtime().tm_min + offset) % 60} * * * *"


def _next_daily():
    # The runner and its localhost server use UTC. This can also cross midnight.
    later = time.gmtime(time.time() + 1800)
    return f"{later.tm_min} {later.tm_hour} * * *"


def _last(key):
    return sql(f"SELECT last_scheduled_for FROM scheduled_job_states WHERE schedule_key={quoted(key)}")


def _delivery(key):
    return sql("SELECT d.status FROM scheduled_job_deliveries d JOIN scheduled_job_states s "
               "ON d.schedule_key=s.schedule_key AND d.scheduled_for=s.last_scheduled_for "
               f"WHERE s.schedule_key={quoted(key)}")


def _settle(key):
    # Success deletes the delivery. A skip can advance the schedule without creating a delivery.
    wait(lambda: _delivery(key) in ("", "skipped", "failed"), "the scheduled job to finish or skip", 35)
    check(_delivery(key) != "failed", "The scheduled worker reported a failed delivery")


def _finish_old_job(bench, kind, key):
    due = _last(key)
    _settle(key)
    _command(bench, "scheduled:dispatch", "--type=" + kind)
    check(_last(key) == due, "The dispatcher recorded a second due time after the edit")


def _dispatch(bench, kind, key, before="", *, queued=False):
    def processed():
        # The minute timer may hold the dispatch lock. Repeat only until
        # Coolify has recorded this minute, even when it skipped the job.
        _command(bench, "scheduled:dispatch", "--type=" + kind)
        stamp = _last(key)
        return stamp and stamp != before

    wait(processed, "the scheduler to process the due minute", 8)
    if queued:
        check(_delivery(key) == "enqueued", "The job was not waiting for a worker before the change")
    else:
        _settle(key)


_PAIR = f"""services:
  web:
    image: {NGINX}
  worker:
    image: {NGINX}
"""
_EXPORT = "cp /tmp/orders /tmp/report"


def _export(bench, route, web):
    parts._status(bench, route, "running")
    docker("exec", web["Id"], "sh", "-ec", "printf first > /tmp/orders")
    task = schedules._task(bench, route, _EXPORT, frequency=_hourly(-2), container="web")
    key = "scheduled-task:" + str(row_id("scheduled_tasks", task.split("/")[-1]))
    bench.step = "Check the first automatic export in the selected web container"
    _dispatch(bench, "tasks", key)
    schedules._outcome(bench, task, timeout=10)
    check(schedules._file(web["Id"], "/tmp/report") == "first", "The first scheduled export is missing")
    docker("exec", web["Id"], "sh", "-ec", "printf second > /tmp/orders")
    return task, key


def _next_export(bench, route, web, task, key):
    parts._status(bench, route, "degraded")
    parts._unchanged(web)
    bench.step = "Check the next scheduled export while only the worker is down"
    previous = {row["uuid"] for row in schedules._history(bench, task)}
    before = _last(key)
    bench.api("PATCH", task, 200, {"frequency": _hourly()})
    _dispatch(bench, "tasks", key, before)
    rows = [row for row in schedules._history(bench, task) if row["uuid"] not in previous]
    exported = schedules._file(web["Id"], "/tmp/report")
    if exported == "second":
        return
    # Run exactly the same task without repairing or restarting either part.
    parts._execute(bench, task, "success")
    manual = schedules._file(web["Id"], "/tmp/report") == "second"
    bench.step = "Compare the scheduled and manual exports in the running web container"
    result = "stale" if exported == "first" else "missing or incorrect"
    raise CheckFailed(f"Scheduler processed the due minute with {len(rows)} new history entries. "
                      f"Web report {result}, manual export succeeded {int(manual)}")


@_bounded
def test_PRSJ_95(bench):
    """Keep scheduled web exports running when the user stops a different service part."""
    route, (web, worker) = service(bench, _PAIR, "web", "worker")
    task, key = _export(bench, route, web)
    parts._stop(bench, parts._part(bench, route, "worker"), worker["Name"].lstrip("/"))
    _next_export(bench, route, web, task, key)


@_bounded
def test_PRSJ_96(bench, git_http, tmp_path):
    """Keep scheduled web exports running after a worker in a Git Compose application exits."""
    repo = compose.Repository(git_http, tmp_path / "checkout")
    repo.publish({compose.COMPOSE: _PAIR})
    app = compose.register(bench, repo)
    compose.deploy(bench, app)
    route = "applications/" + app
    web, worker = compose.part(bench, app), compose.part(bench, app, "worker")
    task, key = _export(bench, route, web)
    bench.step = "Stop only the background worker and wait for Coolify to see it"
    docker("stop", "--time", "3", worker["Id"])
    _next_export(bench, route, web, task, key)


@_bounded
def test_PRSJ_97(bench):
    """Keep the last closing report when a waiting export is changed to run after closing."""
    route, (web,) = service(bench, f"services:\n  web:\n    image: {NGINX}\n", "web")
    task, key = _export(bench, route, web)
    docker("exec", web["Id"], "cp", "/tmp/report", "/tmp/closing")
    before = _last(key)
    bench.step = "Queue the regular export, then move the closing report to a later time"
    with _busy(bench):
        bench.api("PATCH", task, 200, {"frequency": _hourly()})
        _dispatch(bench, "tasks", key, before, queued=True)
        later = _next_daily()
        saved = bench.api("PATCH", task, 200, {"frequency": later, "command": "cp /tmp/orders /tmp/closing"})
        check(saved["frequency"] == later and saved["enabled"], "The future export was not saved")
        check(schedules._file(web["Id"], "/tmp/closing") == "first", "The closing report changed before release")

    bench.step = "Read the saved closing report before the new export is due"
    _finish_old_job(bench, "tasks", key)
    closing = schedules._file(web["Id"], "/tmp/closing")
    regular = schedules._file(web["Id"], "/tmp/report") == "second"
    check(closing in ("first", "second"), "The saved closing report is missing or unreadable")
    check(closing == "first", "The waiting export overwrote the closing report with unfinished orders "
          f"about 30 minutes early. Regular export updated {int(regular)}")


def _shop(bench):
    route, (web,) = service(bench, f"""services:
  web:
    image: {NGINX}
    volumes:
      - orders:/orders
volumes:
  orders: {{}}
""", "web")
    parts._status(bench, route, "running")
    docker("exec", web["Id"], "sh", "-ec", "printf saved > /orders/order")
    return route, web


@_bounded
def test_PRSJ_98(bench):
    """Keep the site online when a waiting live backup is changed to stop the site at a later time."""
    route, web = _shop(bench)
    path = storage._volume(bench, route, "/orders")
    settings = dict(frequency=_hourly(-2), enabled=True, save_s3=False, stop_during_backup=False)
    bench.step = "Check that the scheduled live backup saves the order without stopping the site"
    saved = bench.api("PUT", path, 201, settings)
    key = "scheduled-volume-backup:" + str(row_id("scheduled_volume_backups", saved["uuid"]))
    _dispatch(bench, "volume-backups", key)
    row = schedules._outcome(bench, path, timeout=12)
    data = files._host_output("cat", "--", files._backup_file(row, "volumes"))
    check(storage._members(data).get("order") == b"saved", "The live backup did not save the order")
    parts._unchanged(web)

    before = _last(key)
    bench.step = "Queue another live backup and save a future time for backups with downtime"
    with _busy(bench):
        settings.update(frequency=_hourly())
        bench.api("PUT", path, 200, settings)
        _dispatch(bench, "volume-backups", key, before, queued=True)
        settings.update(frequency=_next_daily(), stop_during_backup=True)
        updated = bench.api("PUT", path, 200, settings)
        check(updated["uuid"] == saved["uuid"] and updated["frequency"] == settings["frequency"]
              and updated["stop_during_backup"], "The new backup time and stop option were not saved together")
        parts._unchanged(web)

    bench.step = "Check the original web container before the new backup time"
    _finish_old_job(bench, "volume-backups", key)
    current = inspect(web["Id"])
    check(current and current["State"]["Running"], "The site is down before the new backup time")
    check(current["State"]["StartedAt"] == web["State"]["StartedAt"],
          "The waiting live backup restarted the site about 30 minutes before the first planned stop")


@_bounded
def test_PRSJ_99(bench):
    """Keep a stopped shop's orders when switching from disk pressure cleanup to cleanup without volume deletion."""
    shop, web = _shop(bench)
    mount = next(m for m in web["Mounts"] if m["Destination"] == "/orders")
    check(mount["Type"] == "volume", "The shop did not get a named volume")
    volume, order = mount["Name"], mount["Source"] + "/order"
    bench.step = "Stop the shop and verify the order in its detached volume"
    bench.api("POST", shop + "/stop?docker_cleanup=false", 200, {})
    wait(lambda: volume in docker("volume", "ls", "-q", "--filter", "dangling=true").splitlines(),
         "the shop volume to be detached", 20)

    def intact():
        return files._file_exists(order) and files._host_output("cat", "--", order) == b"saved"

    def disk_check():
        used = int(subprocess.check_output(["df", "-P", "/"], text=True).splitlines()[-1].split()[4].strip("%"))
        check(0 < used <= 95, "Cannot verify disk usage below the 99 percent limit")
        check(intact(), "The stopped shop lost its order before the queued cleanup")

    route = f"servers/{host(bench)}/docker-cleanup"
    key = "docker-cleanup:" + str(row_id("servers", bench.server))
    original = bench.api("GET", route)
    old = dict(docker_cleanup_threshold=99, force_docker_cleanup=False,
               delete_unused_volumes=True, delete_unused_networks=False)
    new = dict(old, force_docker_cleanup=True, delete_unused_volumes=False)

    def save(options, frequency):
        fields = dict(options, docker_cleanup_frequency=frequency)
        bench.api("PATCH", route, 200, fields)
        saved = bench.api("GET", route)
        check(all(saved[k] == v for k, v in fields.items()), "The cleanup options did not match the save")

    def finished(previous):
        record = wait(lambda: next((r for r in schedules._history(bench, route)
                                    if r["uuid"] not in previous and r.get("finished_at")), None),
                      "a new cleanup result", 20)
        check(record["status"] in ("success", "skipped"), "The cleanup reported failure")

    def history():
        return {r["uuid"] for r in schedules._history(bench, route)}

    disk_check()
    unused = name()
    docker("create", "--name", unused, "--label", "coolify.managed=true", NGINX)
    try:
        # The daily cleanup may already have consumed a recent minute. In
        # that case use Run Now for the forced control and reserve the next
        # free minute for the queued change. Never reset the scheduler.
        def available(offset):
            stamp = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 60 * offset))
            return _last(key)[:16].replace("T", " ") < stamp

        old_checked = False
        for offset, options in ((-2, old), (-1, new)):
            bench.step = "Check each full set of cleanup options separately with the same order"
            previous, before = history(), _last(key)
            if available(offset):
                save(options, _hourly(offset))
                _dispatch(bench, "docker-cleanups", key, before)
            elif options["force_docker_cleanup"]:
                save(options, _hourly(30))
                bench.api("POST", route + "/run", 200, {})
            else:
                continue
            finished(previous)
            check((inspect(unused) is None) == options["force_docker_cleanup"],
                  "Cleanup did not observe the disk threshold or the force option")
            disk_check()
            if options == old:
                old_checked = True

        bench.step = "Queue cleanup below the threshold, then turn on forced cleanup and turn off volume deletion"
        wait(lambda: available(0), "a fresh minute after the daily cleanup", 62)
        previous, before = history(), _last(key)
        with _busy(bench):
            due = _hourly()
            save(old, due)
            _dispatch(bench, "docker-cleanups", key, before, queued=True)
            save(new, due)
            disk_check()
        bench.step = "Check the shop data after the waiting cleanup finishes"
        _settle(key)
        finished(previous)
        present = volume in docker("volume", "ls", "-q").splitlines()
        check(present and intact(), f"Shop volume present {int(present)}, saved order lost. "
              f"Disk below 99 percent, threshold control ran {int(old_checked)}. "
              "Forced cleanup kept the order with volume deletion off until the queued change")
    finally:
        bench.api("PATCH", route, 200, {k: original[k] for k in (*old, "docker_cleanup_frequency")})
