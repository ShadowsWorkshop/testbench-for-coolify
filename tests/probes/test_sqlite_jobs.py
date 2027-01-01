"""Check concurrent API writes and run Go background commands on the disposable runner."""
from concurrent.futures import ThreadPoolExecutor
from subprocess import CalledProcessError, TimeoutExpired
from threading import Barrier

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import containers
from ..running import database, host, inspect
from .test_queue import _app
from .test_running_backups import _path, _size
from .test_schedules import POSTGRES, _backup, _history, _setup_cleanup


def _burst(bench, path, payloads):
    gate = Barrier(len(payloads), timeout=5)
    bench.step = f"Send {len(payloads)} concurrent writes to {path}"

    def write(payload):
        gate.wait()
        try:
            bench.api("POST", path, 201, payload)
        except CheckFailed as error:
            return str(error)
        except httpx.TransportError:
            return "The write request failed in transit"
        return None

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        failures = [failure for failure in pool.map(write, payloads) if failure]
    check(not failures, f"{len(failures)} writes failed. " + ", ".join(sorted(set(failures))))


def _command(bench, command, *options):
    bench.step = f"Run {command}"
    try:
        return docker("exec", "coolify", "coolify", command, *options, logs=True)
    except (CalledProcessError, TimeoutExpired):
        raise CheckFailed(f"{command} did not complete successfully") from None


def _start(bench, app):
    return bench.api("POST", f"applications/{app}/start")["deployment_uuid"]


def _state(bench, deployment, expected, timeout=65):
    def complete():
        row = bench.api("GET", f"deployments/{deployment}")
        if row["status"] in ("queued", "in_progress"):
            return None
        check(row["status"] == expected, f"Expected deployment {expected}, got {row['status']}")
        return row

    bench.step = f"Wait for deployment state {expected}"
    return wait(complete, f"a deployment in state {expected}", timeout)


def test_PRSJ_01(bench):
    """Save twenty projects from concurrent requests and read all twenty back."""
    names = {name() for _ in range(20)}
    _burst(bench, "projects", [{"name": label} for label in sorted(names)])
    bench.step = "Read all projects from the burst"
    rows = [row for row in bench.api("GET", "projects") if row["name"] in names]
    check(len(rows) == len(names) and {row["name"] for row in rows} == names,
          "A project from the concurrent writes is missing or duplicated")


def test_PRSJ_02(bench):
    """Save twenty variables at the same time on one project and check their values."""
    project = bench.project()
    path = f"projects/{project}/envs"
    expected = {f"BENCH_CONCURRENT_{index:02d}": f"saved-{index}" for index in range(20)}
    _burst(bench, path, [{"key": key, "value": value} for key, value in expected.items()])
    bench.step = "Read the shared variables from the burst"
    rows = bench.api("GET", path)
    check(len(rows) == len(expected) and {row["key"]: row["value"] for row in rows} == expected,
          "A shared variable from the concurrent writes is missing, changed or duplicated")


def test_PRSJ_03(bench):
    """Save twenty tags from concurrent requests and read all twenty back."""
    names = {name() for _ in range(20)}
    _burst(bench, "tags", [{"name": label} for label in sorted(names)])
    bench.step = "Read all tags from the burst"
    rows = [row for row in bench.api("GET", "tags") if row["name"] in names]
    check(len(rows) == len(names) and {row["name"] for row in rows} == names,
          "A tag from the concurrent writes is missing or duplicated")


def test_PRSJ_04(bench):
    """Run database cleanup and check it scans the expected tables and keeps current data."""
    project = bench.project()
    output = _command(bench, "cleanup:database", "--yes")
    check("entries from scheduled_task_executions." in output
          and "entries from github_runner_executions." in output, "Cleanup did not scan the expected tables")
    bench.step = "Read the project after cleanup"
    check(bench.api("GET", f"projects/{project}")["uuid"] == project, "Cleanup removed the current project")


def test_PRSJ_05(bench):
    """Dispatch a saved task through the scheduler command and check the worker's write."""
    app = _app(bench)
    _state(bench, _start(bench, app), "finished")
    ids = containers(app)
    check(len(ids) == 1, "Expected one application container for the task")
    container = ids[0]
    frequency = "19 4 21 2 *"
    label = name()
    route = f"applications/{app}/scheduled-tasks"
    task = bench.api("POST", route, 201, {
        "name": label, "command": "echo done >> /tmp/bench-manual-schedule", "frequency": frequency,
        "enabled": True, "use_shell": True,
    })["uuid"]
    route += "/" + task
    check(not _history(bench, route), "The task ran before manual dispatch")
    diagnostics = _command(bench, "scheduled:diagnostics", "--type=tasks")
    check(label in diagnostics, "The saved task is missing from the scheduler diagnostics")
    output = _command(bench, "schedule:run-manual", "--type=tasks", f"--frequency={frequency}", "--max=1")
    check("Dispatched task job for: " + label in output, "The scheduler did not dispatch the saved task")

    def finished():
        rows = _history(bench, route)
        check(len(rows) <= 1, "The scheduler dispatched the task more than once")
        return rows[0] if rows and rows[0]["finished_at"] else None

    bench.step = "Check the worker result and the write in the application container"
    check(wait(finished, "a finished task execution", 35)["status"] == "success", "The scheduled task failed")
    check(docker("exec", container, "cat", "/tmp/bench-manual-schedule") == "done",
          "The task did not write its marker exactly once")


def _image_app(bench):
    server = host(bench)
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    return bench.api("POST", "applications/dockerimage", 201, {
        "name": name(), "project_uuid": project, "environment_uuid": env, "server_uuid": server,
        "docker_registry_image_name": "nginx", "docker_registry_image_tag": "1.29.4-alpine",
        "ports_exposes": "80", "autogenerate_domain": False,
    })["uuid"]


def test_PRSJ_06(bench):
    """Queue three deployments together and verify all three application containers run."""
    apps = [_image_app(bench) for _ in range(3)]
    bench.step = "Queue three deployments at the same time"
    with ThreadPoolExecutor(max_workers=len(apps)) as pool:
        deployments = list(pool.map(lambda app: _start(bench, app), apps))
    check(len(set(deployments)) == len(apps), "The queue returned a duplicate deployment ID")

    def all_finished():
        rows = [bench.api("GET", f"deployments/{uuid}") for uuid in deployments]
        statuses = [row["status"] for row in rows]
        check(all(status in ("queued", "in_progress", "finished") for status in statuses),
              "One or more queued deployments failed")
        return all(status == "finished" for status in statuses)

    wait(all_finished, "all three deployments to finish", 70)
    for app in apps:
        ids = containers(app)
        row = inspect(ids[0]) if len(ids) == 1 else None
        check(row and row["State"]["Running"], "A deployment did not leave a running container")


def test_PRSJ_07(bench):
    """Cancel one of two deployments and check the other deployment still runs."""
    slow = _app(bench, seconds=25)
    other = _image_app(bench)
    first = _start(bench, slow)
    second = _start(bench, other)
    bench.step = "Cancel the slow deployment while another deployment is queued"
    reply = bench.api("POST", f"deployments/{first}/cancel", 200, {})
    check(reply["deployment_uuid"] == first, "Cancel answered for a different deployment")
    _state(bench, first, "cancelled-by-user", timeout=15)
    _state(bench, second, "finished")


def test_PRSJ_08(bench):
    """Retry a failed worker job and prove it records one successful task execution."""
    app = _image_app(bench)
    _state(bench, _start(bench, app), "finished")
    ids = containers(app)
    check(len(ids) == 1, "Expected a container for the retry fixture")
    container = ids[0]
    route = f"applications/{app}/scheduled-tasks"
    task = bench.api("POST", route, 201, {
        "name": name(), "command": "cat /tmp/bench-needed >> /tmp/bench-retried",
        "frequency": "0 3 * * *", "enabled": False, "use_shell": True,
    })["uuid"]
    route += "/" + task
    failed = "workers/failed-jobs"

    def failures():
        return {row["uuid"] for row in bench.api("GET", failed)["failed_jobs"]
                if row["class"].endswith("ScheduledTaskJob")}

    before = failures()
    bench.step = "Run the task with its prerequisite missing"
    bench.api("POST", route + "/execute", 200, {})
    jobs = wait(lambda: failures() - before, "one failed scheduled task job", 25)
    check(len(jobs) == 1, "Expected one new failed job")
    job = next(iter(jobs))
    docker("exec", container, "sh", "-ec", "echo recovered > /tmp/bench-needed")
    bench.step = "Retry the saved failed job"
    bench.api("POST", f"{failed}/{job}/retry", 200, {})
    wait(lambda: any(row.get("finished_at") and row["status"] == "success" for row in _history(bench, route)),
         "a successful retry", 30)
    check(docker("exec", container, "cat", "/tmp/bench-retried") == "recovered", "Expected one retry write")
    check(job not in failures(), "Retry left the failed job in the worker list")


def test_PRSJ_09(bench):
    """Run the Redis cleanup command with the same lock option as the scheduled event."""
    output = _command(bench, "cleanup:redis", "--clear-locks")
    check("Redis cleanup: deleted" in output, "Redis cleanup did not reach its final count")


def test_PRSJ_10(bench):
    """Check the scheduler publishes the daily Redis cleanup and accepts a manual tick."""
    def event():
        rows = bench.api("GET", "workers").get("schedule") or []
        return next((row for row in rows if row["name"] == "cleanup:redis --clear-locks"), None)

    bench.step = "Read the scheduled Redis cleanup"
    row = wait(event, "the Redis cleanup scheduler entry", 30)
    check(row.get("next_run_at"), "The scheduler did not calculate a next Redis cleanup")
    output = _command(bench, "schedule:run")
    check("scheduler: cleanup:redis --clear-locks failed" not in output, "The scheduled Redis cleanup failed")


def test_PRSJ_11(bench):
    """Run the name and deployment queue cleanup commands for saved project data."""
    project = bench.project()
    output = _command(bench, "cleanup:names", "--model=Project", "--dry-run")
    check("Name cleanup:" in output, "The name cleanup did not report its result")
    output = _command(bench, "cleanup:deployment-queue", "--team-id=0")
    check("deployments as failed" in output, "The deployment cleanup did not report its result")
    check(bench.api("GET", f"projects/{project}")["uuid"] == project, "The project is missing after cleanup")


def test_PRSJ_12(bench):
    """Run the stuck-resource, unreachable-server and staged-upload cleanup commands."""
    failures = []
    for command, proof in (
        ("cleanup:stucked-resources", "Cleaned up the stuck resources."),
        ("cleanup:unreachable-servers", "Stopped the checks"),
        ("cleanup:database-import-uploads", "Deleted the old staged uploads."),
        ("uploads:clear", "Deleted the old upload chunks."),
    ):
        try:
            if proof not in _command(bench, command):
                failures.append(command + " did not report completion")
        except CheckFailed as error:
            failures.append(str(error))
    check(not failures, ", ".join(failures))


def test_PRSJ_13(bench):
    """Dispatch a saved database backup schedule and verify it creates a nonempty backup."""
    route, container = database(bench, "postgresql", POSTGRES)
    frequency = "23 4 21 2 *"
    backup = _backup(bench, route, frequency)
    check(not _history(bench, backup), "The backup ran before manual dispatch")

    def ready():
        if not (bench.api("GET", route).get("status") or "").startswith("running"):
            return False
        try:
            docker("exec", container["Id"], "pg_isready", "-h", "127.0.0.1", "-t", "2")
        except (CalledProcessError, TimeoutExpired):
            return False
        return True

    bench.step = "Wait for PostgreSQL to accept TCP connections"
    wait(ready, "a running database that accepts PostgreSQL connections", 30)
    output = _command(bench, "schedule:run-manual", "--type=backups", f"--frequency={frequency}", "--max=1")
    check("Dispatched backup job for:" in output, "The command did not dispatch the saved backup")

    def completed():
        return next((row for row in _history(bench, backup) if row["status"] in ("success", "failed")), None)

    bench.step = "Check the saved backup execution"
    row = wait(completed, "a completed scheduled database backup", 45)
    if row["status"] != "success":
        message = str(row.get("message") or "").casefold()
        kind = next((label for label in ("starting up", "could not connect", "No such container")
                     if label.casefold() in message), "other")
        raise CheckFailed(f"The scheduled backup execution reported failure ({kind})")
    reported = row.get("size")
    check(reported is not None, "The successful backup execution is missing its size field")
    check(str(reported).isdigit() and int(reported) > 0, "The successful backup execution has no positive size")
    filename = _path(row, "databases")
    actual = _size(filename)
    check(actual > 0, "The scheduled backup file exists but is empty")
    check(actual == int(reported), "The scheduled backup file size differs from the execution size")


def test_PRSJ_14(bench):
    """Dispatch a due Docker cleanup and preserve an unused container below the threshold."""
    image = "nginx:1.29.4-alpine"
    docker("pull", image)
    route, previous, sentinel, original = _setup_cleanup(bench, f"servers/{host(bench)}", image)
    try:
        _command(bench, "scheduled:dispatch", "--type=docker-cleanups")

        def completed():
            return next((row for row in _history(bench, route) if row["uuid"] not in previous
                         and row.get("finished_at")), None)

        row = wait(completed, "a completed scheduled Docker cleanup", 70)
        check(row["status"] in ("success", "skipped"), "The scheduled Docker cleanup failed")
        check(inspect(sentinel) is not None, "Cleanup removed a container below the threshold")
    finally:
        bench.api("PATCH", route, 200, original)
        if inspect(sentinel) is not None:
            docker("rm", sentinel)


def test_PRSJ_15(bench):
    """Check the local runner server through the validation queue and scheduler diagnostics."""
    bench.prepare_server()
    output = _command(bench, "scheduled:diagnostics", "--type=server-jobs")
    check("Server Manager Jobs" in output and "localhost" in output,
          "Scheduler diagnostics did not list the validated local server")
