from urllib.parse import quote

from playwright.sync_api import expect

from .bench import check, docker, name, wait
from .deployment import containers, create, deploy, remove, verify


def worker(bench):
    nodes = bench.api("GET", "workers")["nodes"]
    check(len(nodes) == 1, "Expected one worker on the disposable instance")
    return nodes[0]


def task_fixture(bench, command):
    project, app, _, marker = create(bench)
    deploy(bench, app)
    endpoint = verify(bench, app, marker)
    container, = containers(app)
    bench.step = "Create a task with automatic scheduling disabled"
    route = f"applications/{app}/scheduled-tasks"
    task = bench.api("POST", route, 201, dict(name=name(), command=command,
                     frequency="0 0 * * *", enabled=False, use_shell=True))
    return project, app, endpoint, container, route + "/" + task["uuid"]


def executions(bench, task, expected):
    def finished():
        rows = bench.api("GET", task + "/executions")
        check(len(rows) <= len(expected), "Unexpected extra task execution")
        if len(rows) < len(expected) or any(not row["finished_at"] for row in rows):
            return False
        check([row["status"] for row in rows] == expected, "Unexpected task execution status")
        return True

    wait(finished, "task results in newest-first order: " + ", ".join(expected))


def test_APP_09(bench):
    project, app, endpoint, container, task = task_fixture(bench, "echo done >> /tmp/manual-runs")
    bench.step = "Check the disabled schedule has no executions"
    check(not bench.api("GET", task + "/executions"), "Task ran before manual request")
    for count in (1, 2):
        bench.step = f"Verify one task record and one write per manual run, request {count}"
        bench.api("POST", task + "/execute", 200, {})
        executions(bench, task, ["success"] * count)
        writes = docker("exec", container, "cat", "/tmp/manual-runs").splitlines()
        check(writes == ["done"] * count, "Manual execution missed or duplicated a write")
    remove(bench, project, app, endpoint)


def test_GO_01(bench, page):
    project, app, endpoint, container, task = task_fixture(bench, "echo ran >> /tmp/task-runs")
    node = worker(bench)
    host = node["host"]
    route = "workers/" + quote(host, safe="")
    bench.step = "Compare the worker host and pool sizes with Settings"
    check(node["state"] == "running" and node["pools"], "No active worker pools")
    page.goto("/settings/workers")
    main = page.get_by_role("main")
    expect(main.get_by_role("button", name="Pause " + host, exact=True)).to_be_visible()
    for pool in node["pools"]:
        meter = main.get_by_role("meter", name="Busy slots of " + pool["name"], exact=True)
        expect(meter).to_have_attribute("aria-valuemax", str(pool["slots"]))

    bench.step = "Pause the worker and verify the task stays queued across reports"
    bench.api("POST", route + "/pause", 200, {})
    try:
        wait(lambda: worker(bench)["state"] == "paused", "paused worker")
        page.reload()
        expect(main.get_by_role("button", name="Continue " + host, exact=True)).to_be_visible()
        bench.api("POST", task + "/execute", 200, {})

        def queued():
            return [j["id"] for j in bench.api("GET", "workers")["queued_jobs"]
                    if j["class"].endswith("ScheduledTaskJob")]

        jobs = wait(queued, "queued scheduled task")
        seen = worker(bench)["seen_at"]
        wait(lambda: worker(bench)["seen_at"] > seen, "another worker report")
        check(len(jobs) == 1 and queued() == jobs, "The paused worker consumed the task")
        check(not bench.api("GET", task + "/executions"), "Task started before continue")
        docker("exec", container, "sh", "-ec", "test ! -e /tmp/task-runs")
    finally:
        bench.api("POST", route + "/continue", 200, {})
    bench.step = "Confirm one execution after continuing the worker"
    wait(lambda: worker(bench)["state"] == "running", "running worker")
    executions(bench, task, ["success"])
    check(docker("exec", container, "cat", "/tmp/task-runs") == "ran", "Expected one task write")
    check(not queued(), "Task still queued after completion")
    remove(bench, project, app, endpoint)


def test_GO_02(bench):
    bench.step = "Change a worker pool capacity and restore the original limit"
    node = worker(bench)
    pool = node["pools"][0]
    route = "workers/" + quote(node["host"], safe="") + "/slots"

    def resize(value, expected):
        bench.api("POST", route, 200, {"pool": pool["name"], "slots": value})
        wait(lambda: any(p["name"] == pool["name"] and p["slots"] == expected
                         for p in worker(bench)["pools"]), f"pool capacity of {expected}")

    changed = 2 if pool["slots"] == 1 else 1
    try:
        resize(changed, changed)
    finally:
        restore = None if pool["slots"] == pool["default_slots"] else pool["slots"]
        resize(restore, pool["slots"])

    project, app, endpoint, container, task = task_fixture(
        bench, "cat /tmp/required-input >> /tmp/task-runs")
    bench.step = "Find the failed job for a task with a missing prerequisite"
    failed = "workers/failed-jobs"

    def failures():
        return {j["uuid"] for j in bench.api("GET", failed)["failed_jobs"]
                if j["class"].endswith("ScheduledTaskJob")}

    before = failures()
    bench.api("POST", task + "/execute", 200, {})
    executions(bench, task, ["failed"])
    new = wait(lambda: failures() - before, "a failed scheduled task job")
    check(len(new) == 1, "Expected exactly one new failed task")
    job = failed + "/" + next(iter(new))
    detail = bench.api("GET", job)
    check(detail["uuid"] in new and detail["error"], "Failed job is missing its error")
    bench.step = "Supply the prerequisite and retry the failed job once"
    docker("exec", container, "sh", "-ec", "echo recovered > /tmp/required-input")
    bench.api("POST", job + "/retry", 200, {})
    executions(bench, task, ["success", "failed"])
    check(docker("exec", container, "cat", "/tmp/task-runs") == "recovered", "Expected one retry write")
    check(not failures() - before, "Failed job still listed after retry")
    remove(bench, project, app, endpoint)
