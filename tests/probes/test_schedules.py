import subprocess
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import containers
from ..running import application, database, host, inspect, redeploy
from ..workloads import healthy, postgres

MINUTE = "* * * * *"
POSTGRES = "postgres:15.15-alpine"
MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()


def _now():
    return datetime.now(timezone.utc)


def _time(value):
    check(isinstance(value, str) and value, "The execution timestamp is missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise CheckFailed("The execution timestamp has an invalid format") from None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def _history(bench, route):
    rows = bench.api("GET", route + "/executions")
    return rows if isinstance(rows, list) else rows["executions"]


def _task(bench, app, command, frequency=MINUTE, *, enabled=True, **fields):
    bench.step = "Save a scheduled task through the API"
    route = app + "/scheduled-tasks"
    row = bench.api("POST", route, 201, {"name": name(), "frequency": frequency, "command": command,
                                         "enabled": enabled} | fields)
    return route + "/" + row["uuid"]


def _backup(bench, database_route, frequency=MINUTE, *, enabled=True):
    bench.step = "Save a local database backup schedule without requesting an immediate run"
    route = database_route + "/backups"
    row = bench.api("POST", route, 201, {"frequency": frequency, "enabled": enabled, "save_s3": False})
    return route + "/" + row["uuid"]


def _file(container, path):
    try:
        return docker("exec", container, "cat", path)
    except subprocess.CalledProcessError:
        return None


def _finished(rows):
    return [row for row in rows if row.get("finished_at") and row["status"] in ("success", "failed", "skipped")]


def _outcome(bench, route, expected="success", timeout=100):
    rows = wait(lambda: _finished(_history(bench, route)), "a completed scheduled task execution", timeout)
    check(rows[0]["status"] == expected, f"The task did not report {expected}")
    return rows[0]


def _after_tick(bench, control, after, *, before=None, timeout=100):
    def witnessed():
        return next((row for row in _finished(_history(bench, control)) if row["status"] == "success"
                     and _time(row["started_at"]) >= after
                     and (before is None or _time(row["started_at"]) < before)), None)

    return wait(witnessed, "a completed control run during the observation window", timeout)


def _capture(call):
    try:
        return call()
    except CheckFailed as error:
        return error


def _ready(value):
    if isinstance(value, CheckFailed):
        raise value
    return value


def _cron_due():
    due = _now().replace(second=0, microsecond=0) + timedelta(minutes=2)
    local = due.astimezone(ZoneInfo("Asia/Kathmandu"))
    # A two-element range with step two includes only the selected minute.
    minutes = f"{local.minute}-{local.minute + 1}/2" if local.minute < 59 else "59"
    days = "MON-FRI" if local.weekday() < 5 else ("SAT" if local.weekday() == 5 else "7")
    return due, f"{minutes} {local.hour} * {MONTHS[local.month - 1]} {days}"


@pytest.fixture(scope="module")
def schedules(instance):
    bench = instance
    server = "servers/" + host(bench)
    original = bench.api("GET", server)["settings"]["server_timezone"]
    app, _, container = application(bench)
    stopped, _, old = application(bench)
    bench.step = "Stop a second application before registering its minute task"
    wait(lambda: (bench.api("GET", stopped).get("status") or "").startswith("running"),
         "running status of the second application", 90)
    bench.api("POST", stopped + "/stop", 200, {})
    wait(lambda: not containers(stopped.split("/")[1])
         and (bench.api("GET", stopped).get("status") or "").startswith("exited"),
         "the second application to stop", 90)

    state = {"app": app, "container": container["Id"], "started": container["State"]["StartedAt"],
             "stopped": stopped, "old": old["Id"]}
    commands = {
        "control": """printf '%s\n' "it's a probe" 'second line' | tr 'a-z' 'A-Z' && touch /tmp/sc-control""",
        "disabled": "touch /tmp/sc-disabled",
        "removed": "printf '%s\n' run >> /tmp/sc-removed",
        "long": "mkdir /tmp/sc-lock || { touch /tmp/sc-overlap; exit 9; }; "
                "trap 'rmdir /tmp/sc-lock' EXIT; sleep 85; touch /tmp/sc-long-done",
        "timeout": "touch /tmp/sc-timeout-started; sleep 25; printf 'late output'",
        "failed": """cat /tmp/sc-failure-output | tr 'a-z' 'A-Z' >&2 && exit 7""",
    }
    bench.step = "Write a synthetic two-line input for the failing task"
    docker("exec", container["Id"], "sh", "-c", "printf 'first line\nsecond line\n' > /tmp/sc-failure-output")
    for key, command in commands.items():
        fields = {"timeout": 5} if key == "timeout" else {}
        state[key] = _capture(lambda: _task(bench, app, command, enabled=key != "disabled", **fields))
        if key == "disabled":
            state["disabled_since"] = _now().replace(second=0, microsecond=0) + timedelta(minutes=1)
    state["wake"] = _capture(lambda: _task(bench, stopped, "cat /etc/hostname > /tmp/sc-woke"))
    state["wake_since"] = _now().replace(second=0, microsecond=0) + timedelta(minutes=1)
    # The unedited date is seven months away and cannot be picked up by cron catch-up.
    future_month = (_now().month + 6) % 12 + 1
    state["edited"] = _capture(lambda: _task(bench, app, "touch /tmp/sc-edited", f"0 0 1 {future_month} *"))
    if not isinstance(state["edited"], CheckFailed):
        bench.step = "Change the dormant task to every minute without restarting"
        state["edited"] = _capture(lambda: _edit(bench, state["edited"]))

    try:
        def prepare_backup():
            route, row = database(bench, "postgresql", POSTGRES)
            healthy(row["Id"])
            postgres(row["Id"], "CREATE TABLE schedule_probe (value text); INSERT INTO schedule_probe VALUES ('fixture')")
            return route

        state["database"] = _capture(prepare_backup)
        if not isinstance(state["database"], CheckFailed):
            route = state["database"]
            state["backup_active"] = _capture(lambda: _backup(bench, route))
            state["backup_disabled"] = _capture(lambda: _backup(bench, route, enabled=False))
            state["backup_since"] = _now().replace(second=0, microsecond=0) + timedelta(minutes=1)

        bench.step = "Set the server timezone while the instance stays in UTC"
        zone_result = _capture(lambda: bench.api("PATCH", server, 201, {"server_timezone": "Asia/Kathmandu"}))
        due, cron = _cron_due()
        state["due"] = due
        state["zone"] = zone_result if isinstance(zone_result, CheckFailed) else _capture(
            lambda: _task(bench, app, "touch /tmp/sc-zone", cron))
        if not isinstance(state["database"], CheckFailed):
            state["zone_backup"] = zone_result if isinstance(zone_result, CheckFailed) else _capture(
                lambda: _backup(bench, state["database"], cron))
        state["cleanup"] = _capture(lambda: _setup_cleanup(bench, server, container["Config"]["Image"]))
        yield state
    finally:
        try:
            cleanup = state.get("cleanup")
            if cleanup and not isinstance(cleanup, CheckFailed):
                route, _, sentinel, settings = cleanup
                bench.step = "Restore the original Docker cleanup settings"
                try:
                    bench.api("PATCH", route, 200, settings)
                finally:
                    if inspect(sentinel):
                        docker("rm", sentinel)
        finally:
            bench.step = "Restore the original server timezone"
            if original:
                bench.api("PATCH", server, 201, {"server_timezone": original})


def _edit(bench, task):
    row = bench.api("PATCH", task, 200, {"frequency": MINUTE})
    check(row.get("frequency") == MINUTE, "The new frequency was not saved")
    return task


def test_PRSC_01(bench, schedules):
    """Keep automatic task history newest first with multiline shell output and durations."""
    task = _ready(schedules["control"])
    bench.step = "Read two automatic executions of the minute task"

    def twice():
        rows = _finished(_history(bench, task))
        return rows if len(rows) >= 2 else None

    rows = wait(twice, "two completed minute-task executions", 125)
    starts = [_time(row["started_at"]) for row in rows]
    check(starts == sorted(starts, reverse=True), "Task history is not newest first")
    for row in rows[:2]:
        check(row["status"] == "success", "A minute-task execution failed")
        check((row.get("message") or "").strip() == "IT'S A PROBE\nSECOND LINE",
              "The execution lost quoted or multiline command output")
        duration = row.get("duration")
        elapsed = (_time(row["finished_at"]) - _time(row["started_at"])).total_seconds()
        check(duration is not None and 0 <= float(duration) and abs(float(duration) - elapsed) <= 2,
              "The recorded duration does not match the execution timestamps")


def test_PRSC_02(bench, schedules):
    """Leave a disabled minute task idle while the scheduler runs its enabled sibling."""
    task = _ready(schedules["disabled"])
    bench.step = "Observe an enabled task tick after the disabled task was created"
    _after_tick(bench, _ready(schedules["control"]), schedules["disabled_since"])
    bench.step = "Check that the disabled task produced no execution or file"
    check(not _history(bench, task), "The disabled task has an execution record")
    check(_file(schedules["container"], "/tmp/sc-disabled") is None, "The disabled task wrote a file")


def test_PRSC_03(bench, schedules):
    """Stop running a minute task once its schedule has been deleted."""
    task = _ready(schedules["removed"])
    bench.step = "Verify the task produced an automatic execution before deletion"
    _outcome(bench, task)
    bench.step = "Delete the running schedule and record its current output"
    bench.api("DELETE", task)
    before = _file(schedules["container"], "/tmp/sc-removed")
    check(before, "The scheduled task did not write its file")
    after = _now().replace(second=0, microsecond=0) + timedelta(minutes=1)
    _after_tick(bench, _ready(schedules["control"]), after)
    bench.step = "Check that the deleted schedule did not write again"
    check(_file(schedules["container"], "/tmp/sc-removed") == before, "The deleted task ran again")


def test_PRSC_04(bench, schedules):
    """Run the updated frequency without replacing the application container."""
    bench.step = "Find an automatic execution after the frequency edit"
    _outcome(bench, _ready(schedules["edited"]))
    bench.step = "Check the task file in the original application container"
    row = inspect(schedules["container"])
    check(row and row["State"]["Running"] and row["State"]["StartedAt"] == schedules["started"],
          "The application container restarted after the schedule edit")
    check(_file(row["Id"], "/tmp/sc-edited") == "", "The new frequency did not run in the original container")


def test_PRSC_05(bench, schedules):
    """Use the server time zone and named cron fields when dispatching tasks and backups."""
    due = schedules["due"]
    bench.step = "Wait for the task due in Kathmandu rather than in instance UTC"
    row = _outcome(bench, _ready(schedules["zone"]), timeout=155)
    check(due <= _time(row["started_at"]) < due + timedelta(minutes=2), "The task ran outside its server-time window")
    check(_file(schedules["container"], "/tmp/sc-zone") == "", "The time-zone task did not run in its container")

    bench.step = "Read the database backup due in the same server-time window"
    route = _ready(schedules["zone_backup"])
    backups = wait(lambda: [entry for entry in _history(bench, route)
                            if entry["status"] in ("success", "failed")], "a time-zone backup execution", 90)
    row = backups[0]
    check(row["status"] == "success" and int(row.get("size") or 0) > 0, "The time-zone backup did not produce data")
    check(due <= _time(row.get("created_at")) < due + timedelta(minutes=2),
          "The backup ran outside its server-time window")


def test_PRSC_06(bench, schedules):
    """Skip overlapping starts while a long-running minute task is still active."""
    bench.step = "Read a complete run of the task that lasts longer than a minute"
    row = _outcome(bench, _ready(schedules["long"]), timeout=130)
    check(float(row.get("duration") or 0) >= 60, "The long run did not span a scheduled interval")
    bench.step = "Verify the scheduler ran its control during the long task"
    _after_tick(bench, _ready(schedules["control"]), _time(row["started_at"]) + timedelta(seconds=5),
                before=_time(row["finished_at"]), timeout=35)
    bench.step = "Check the long task completed without a concurrent start"
    check(_file(schedules["container"], "/tmp/sc-long-done") == "", "The long task did not complete its command")
    check(_file(schedules["container"], "/tmp/sc-overlap") is None, "Two runs of the scheduled task overlapped")


def test_PRSC_07(bench, schedules):
    """Report a timed-out automatic task as failed before its full command duration."""
    bench.step = "Read the automatic execution of the task with a five-second timeout"
    row = _outcome(bench, _ready(schedules["timeout"]), "failed")
    check(_file(schedules["container"], "/tmp/sc-timeout-started") == "", "The timed task never entered the container")
    check(row.get("duration") is not None and float(row["duration"]) < 25,
          "The automatic task ran for the full command duration")
    check(bool(row.get("message")), "The timed-out execution has no diagnostic message")


def test_PRSC_08(bench, schedules):
    """Preserve multiline stderr when an automatic shell task exits with a failure."""
    bench.step = "Read the failed automatic execution"
    row = _outcome(bench, _ready(schedules["failed"]), "failed")
    check("FIRST LINE\nSECOND LINE" in (row.get("message") or ""),
          "The failed execution did not preserve multiline stderr")


def test_PRSC_09(bench, schedules):
    """Run the enabled minute backup and leave its disabled sibling idle."""
    active, disabled = _ready(schedules["backup_active"]), _ready(schedules["backup_disabled"])
    bench.step = "Read the enabled minute backup without requesting a manual run"
    rows = wait(lambda: [row for row in _history(bench, active) if row["status"] in ("success", "failed")
                         and _time(row["created_at"]) >= schedules["backup_since"]],
                "an automatic backup execution", 100)
    check(rows[0]["status"] == "success" and int(rows[0].get("size") or 0) > 0 and rows[0].get("filename"),
          "The automatic backup has no successful local output")
    bench.step = "Read the disabled backup execution list"
    check(not _history(bench, disabled), "The disabled database backup ran")


def test_PRSC_10(bench, schedules):
    """Resume a stopped application's schedule automatically in its replacement container."""
    task = _ready(schedules["wake"])
    bench.step = "Observe a scheduler tick while the target application is stopped"
    _after_tick(bench, _ready(schedules["control"]), schedules["wake_since"])
    rows = _history(bench, task)
    check(all(row["status"] == "skipped" for row in rows), "The stopped application started a task")

    bench.step = "Redeploy the stopped application without editing its schedule"
    container = redeploy(bench, schedules["stopped"])["Id"]
    check(container != schedules["old"], "The redeployment reused the stopped container")
    bench.step = "Wait for automatic execution in the replacement container"
    hostname = docker("exec", container, "cat", "/etc/hostname")
    wait(lambda: _file(container, "/tmp/sc-woke") == hostname,
         "a task marker written by the replacement container", 105)


def test_PRSC_11(bench, schedules):
    """Accept named frequencies and Sunday seven in task and backup schedules."""
    app, database_route = schedules["app"], _ready(schedules["database"])
    frequencies = {
        "hourly": ("hourly", "@hourly", "0 * * * *"),
        "daily": ("daily", "@daily", "0 0 * * *"),
        "5-55/10 * * * *": ("5-55/10 * * * *",),
        "0 9-17 * * *": ("0 9-17 * * *",),
        "0 0 * JAN *": ("0 0 * JAN *", "0 0 * 1 *"),
        "0 0 * * MON": ("0 0 * * MON", "0 0 * * 1"),
        "0 0 * * MON-FRI": ("0 0 * * MON-FRI", "0 0 * * 1-5"),
        "0 0 * * 7": ("0 0 * * 7", "0 0 * * 0", "0 0 * * SUN"),
    }
    created = {}
    failures = []
    for frequency, accepted in frequencies.items():
        task = _capture(lambda: _task(bench, app, "true", frequency, enabled=False))
        backup = _capture(lambda: _backup(bench, database_route, frequency, enabled=False))
        for kind, route in (("task", task), ("backup", backup)):
            if isinstance(route, CheckFailed):
                failures.append(f"{kind} rejected {frequency}")
            else:
                created[route.rsplit("/", 1)[1]] = (kind, frequency, accepted)
    bench.step = "Read back the accepted task and backup frequencies"
    tasks = bench.api("GET", app + "/scheduled-tasks")
    backups = bench.api("GET", database_route + "/backups")
    if isinstance(backups, dict):
        backups = backups["backups"]
    saved = {row["uuid"]: row["frequency"] for row in [*tasks, *backups]}
    for uuid, (kind, frequency, accepted) in created.items():
        if saved.get(uuid) not in accepted:
            failures.append(f"{kind} changed {frequency}")
    check(not failures, ", ".join(failures))


def _setup_cleanup(bench, server, image):
    route = server + "/docker-cleanup"
    bench.step = "Read disk usage and Docker cleanup settings"
    used = int(subprocess.check_output(["df", "-P", "/"], text=True).splitlines()[-1].split()[4].strip("%"))
    check(used <= 95, "The runner does not have enough free space for the below-threshold check")
    original = bench.api("GET", route)
    previous = {row["uuid"] for row in _history(bench, route)}
    fields = {"docker_cleanup_frequency": MINUTE, "docker_cleanup_threshold": 99,
              "force_docker_cleanup": False, "delete_unused_volumes": False, "delete_unused_networks": False}
    sentinel = "prsc-cleanup-" + name()
    docker("create", "--name", sentinel, "--label", "coolify.managed=true", image)
    try:
        bench.step = "Schedule minute cleanup with the disk threshold above current usage"
        bench.api("PATCH", route, 200, fields)
    except CheckFailed:
        docker("rm", sentinel)
        raise
    return route, previous, sentinel, {key: original[key] for key in fields}


def test_PRSC_12(bench, schedules):
    """Record a scheduled cleanup without pruning containers below the disk threshold."""
    route, previous, sentinel, _ = _ready(schedules["cleanup"])

    def completed():
        return next((row for row in _history(bench, route) if row["uuid"] not in previous
                     and row.get("finished_at")), None)

    bench.step = "Compare the scheduled cleanup result with the unused container"
    row = wait(completed, "a completed automatic Docker cleanup execution", 100)
    check(row["status"] in ("success", "skipped"), "The below-threshold cleanup reported failure")
    check(inspect(sentinel) is not None, "Scheduled cleanup pruned an unused container below the threshold")
