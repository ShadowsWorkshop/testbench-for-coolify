"""Check concurrent API writes and run Go background commands on the disposable runner."""
from concurrent.futures import ThreadPoolExecutor
from subprocess import CalledProcessError, TimeoutExpired
from threading import Barrier

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..running import application
from .test_schedules import _history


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
    app, _, container = application(bench)
    frequency = "19 4 21 2 *"
    label = name()
    route = app + "/scheduled-tasks"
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
