"""Check what a single save changes outside the field that the user edited."""

import signal
import subprocess
import time

import pytest
from playwright.sync_api import Error as BrowserError

from ..bench import CheckFailed, check, name, wait
from ..deployment import encoded, queue
from ..running import inspect
from .test_config_roundtrip import _changed, _snapshot
from .test_databases import _backup
from .test_running_backups import POSTGRES, _executions, _path, _query, _write_row
from .test_service_edits import _edit, _part, _stopped
from .test_status import ACTIVE, NGINX, _app, _app_containers, _location


@pytest.fixture(autouse=True)
def _case_budget():
    """Bound the combined API, browser and Docker waits on the Linux runner."""
    def expired(signum, frame):
        raise TimeoutError("The single edit check timed out")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(95)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _service_state(bench, route, containers=()):
    return _snapshot(bench, route, containers, ["applications", "databases", "envs", "storages"], {})


def _start(bench, route):
    bench.api("POST", route + "/start", 200, {})
    container = "web-" + route.split("/")[1]
    wait(lambda: (inspect(container) or {}).get("State", {}).get("Running"), "running web container", 50)
    return container


def _differences(before, after):
    # Include the columns in the result without printing a key, a value or a Docker label.
    return ", ".join(sorted(_changed(before, after)))


def test_PRCR_08(bench):
    """Keep the comments on service variables when editing only the service description."""
    route = _stopped(bench, f"""services:
  web:
    image: {NGINX}
    environment:
      APP_URL: ${{SERVICE_URL_WEB}}
      APP_ENV: ${{APP_ENV:-production}}
""")
    bench.step = "Start the service before adding the two comments"
    container = _start(bench, route)
    bench.step = "Save a comment on a URL reference and one on an ordinary variable"
    notes = {"APP_URL": "Used in links sent by email", "APP_ENV": "Selects the display theme"}
    for key, comment in notes.items():
        bench.api("PATCH", route + "/envs", 201, dict(key=key, comment=comment))
    before = _service_state(bench, route, [container])
    ids = {key: uid for uid, key in before["envs"]["key"].items()}
    check(all(before["envs"]["comment"].get(ids.get(key)) == note for key, note in notes.items()),
          "The service did not save both comments")
    # ServicesController.php:1386 parses even a description edit. parsers.php:3668-3677 and
    # compose/parser.go:210-211, variables.go:168-174 write the Compose comment again.
    bench.step = "Edit only the description of the running service"
    description = name()
    bench.api("PATCH", route, 200, dict(description=description))
    after = _service_state(bench, route, [container])
    check(after["resource"]["description"] == description, "The service description did not change")
    check(before["resource"]["docker_compose_raw"] == after["resource"]["docker_compose_raw"],
          "The description edit replaced the Compose file")
    comments = after["envs"]["comment"]
    check(comments.get(ids["APP_ENV"]) == notes["APP_ENV"], "The ordinary variable lost its comment")
    check(comments.get(ids["APP_URL"]) == notes["APP_URL"],
          "Changing the service description lost the comment on a URL variable. " + _differences(before, after))


def test_PRCR_09(bench):
    """Keep a worker out of Compose when adding a note to its retained settings."""
    active = f"services:\n  web:\n    image: {NGINX}\n"
    route = _stopped(bench, active + f"  worker:\n    image: {NGINX}\n    restart: on-failure\n")
    worker = _part(bench, route, "worker")
    _edit(bench, route, active)
    bench.step = "Check that editing the active part leaves the worker out of Compose"
    web = _part(bench, route, "web")
    bench.api("PATCH", web, 200, {"description": "Handles requests"})
    before = _service_state(bench, route)
    raw = before["resource"]["docker_compose_raw"]
    check("worker:" not in raw and "web:" in raw and inspect("worker-" + route.split("/")[1]) is None,
          "The control still has a worker")
    # The dashboard says to add the part back to use it. Both save paths call updateCompose
    # even for a note. services.php:405-411 and compose/update.go:54-59 add a missing image path.
    bench.step = "Add a note to the removed worker without editing Compose"
    note = "Retired after the queue moved"
    bench.api("PATCH", worker, 200, {"description": note})
    after = _service_state(bench, route)
    check(bench.api("GET", worker)["description"] == note, "The worker note was not saved")
    if "worker:" in after["resource"]["docker_compose_raw"]:
        bench.step = "Check whether the removed worker starts with the service"
        _start(bench, route)
        worker_name = "worker-" + route.split("/")[1]
        wait(lambda: (inspect(worker_name) or {}).get("State", {}).get("Running"),
             "the worker added back to Compose by the note", 15)
        check(False, "Adding a note brought back a removed worker and started it on the next service start. "
              + _differences(before, after))
    check(raw == after["resource"]["docker_compose_raw"], "A note on the worker changed docker_compose_raw")


def test_PRCR_10(bench):
    """Keep user comments in the Compose file when updating one container image."""
    note = "# Keep uploads in the nightly backup"
    route = _stopped(bench, f"""services:
  web:
    image: nginx:1.27.5-alpine
  files:
    image: {NGINX}
    volumes:
      {note}
      - uploads:/uploads
volumes:
  uploads:
""")
    web = _part(bench, route, "web")
    bench.step = "Confirm the note survives saving the web display name"
    bench.api("PATCH", web, 200, {"human_name": "Web frontend"})
    before = _service_state(bench, route)
    check(note in before["resource"]["docker_compose_raw"], "The control did not keep the Compose comment")
    # services.php:408-411 and compose/update.go:55-58 serialize the whole file for one image.
    bench.step = "Change only the web image and read the original Compose text again"
    bench.api("PATCH", web, 200, {"image": NGINX})
    after = _service_state(bench, route)
    raw = after["resource"]["docker_compose_raw"]
    check(bench.api("GET", web)["image"] == NGINX and "nginx:1.27.5-alpine" not in raw,
          "The web image did not change in Compose")
    check("uploads:/uploads" in raw and not any(
        field.startswith("persistent_storages.") for field in _changed(before, after)),
          "Updating the web image changed the other container's volume")
    check(note in raw, "Updating one image erased the backup note on another container's volume. "
          + _differences(before, after))


def test_PRCR_11(bench):
    """Keep the enabled Coolify health check settings when removing the unused Dockerfile check."""
    base = f"FROM {NGINX}\nEXPOSE 80\n"
    route = _app(bench, _location(bench), dockerfile=base, instant_deploy=False)
    bench.step = "Confirm Coolify detects the Dockerfile health check"
    native = "HEALTHCHECK --interval=30s CMD nginx -t\n"
    bench.api("PATCH", route, 200, {"dockerfile": encoded(base + native)})
    check(int(bench.api("GET", route)["health_check_interval"]) == 30,
          "The control Dockerfile health check was not detected")

    bench.step = "Enable and deploy a separate Coolify health check with its own timings"
    timings = dict(health_check_interval=7, health_check_timeout=3,
                   health_check_retries=6, health_check_start_period=12)
    command = "test -f /etc/nginx/nginx.conf"
    bench.api("PATCH", route, 200, timings | dict(
        health_check_enabled=True, health_check_type="cmd", health_check_command=command))
    job = queue(bench, route.split("/")[1])

    def deployed():
        status = bench.api("GET", "deployments/" + job)["status"]
        if status in ACTIVE:
            return None
        check(status == "finished", "The control deployment failed")
        return _app_containers(route)

    containers = wait(deployed, "the running application with the Coolify check", 65)
    before = _snapshot(bench, route, containers, ["storages"], {})
    control = before["Docker[0].Config"].get("Healthcheck") or {}
    check(command in control.get("Test", []) and control.get("Interval") == 7_000_000_000,
          "Docker did not use the enabled Coolify check")
    check(all(int(before["resource"][key]) == value for key, value in timings.items()),
          "The control did not keep the Coolify health check settings")

    # The dashboard says the enabled check replaces the Dockerfile one. Application.php:3910-3913,
    # 3960-3967 and application/healthcheck.go:34-35 reset the active check's timings as well.
    bench.step = "Remove only the unused HEALTHCHECK instruction"
    bench.api("PATCH", route, 200, {"dockerfile": encoded(base)})
    after = _snapshot(bench, route, containers, ["storages"], {})
    saved = after["resource"]
    check(saved["dockerfile"].strip() == base.strip(), "The Dockerfile change did not save")
    check(saved["health_check_enabled"] and saved["health_check_command"] == command,
          "Removing the unused Dockerfile check disabled or replaced the active Coolify check")
    check(all(saved[key] == before["resource"][key] for key in timings),
          "Removing the unused Dockerfile check reset the active Coolify check's timings. "
          + _differences(before, after))


def test_PRCR_12(bench, page):
    """Keep creation order after editing one application variable in the alphabetical developer view."""
    deadline = time.monotonic() + 80
    where = _location(bench)
    route = _app(bench, where, dockerfile=f"FROM {NGINX}\nEXPOSE 80\n", instant_deploy=False)
    path = (f"/project/{where['project_uuid']}/environment/{where['environment_uuid']}"
            f"/application/{route.split('/')[1]}/environment-variables")
    bench.step = "Create three display settings in a different order from their alphabetic order"
    values = {"SITE_TITLE": "Shop", "APP_COLOR": "blue", "LANGUAGE": "English"}
    for key, value in values.items():
        bench.api("POST", route + "/envs", 201, dict(key=key, value=value))

    def timeout():
        return max(1, min(8000, int((deadline - time.monotonic()) * 1000)))

    def editor(alphabetic):
        bench.api("PATCH", route, 200, {"is_env_sorting_enabled": alphabetic})
        page.goto(path, timeout=timeout())
        page.get_by_role("button", name="Developer view").first.click(timeout=timeout())
        area = page.get_by_label("Production", exact=True).filter(visible=True).first
        text = wait(lambda: area.input_value(timeout=timeout()) or None, "the production editor",
                    max(1, min(7, deadline - time.monotonic())))
        pairs = [line.split("=", 1) for line in text.splitlines() if "=" in line and not line.startswith("#")]
        check({k: v for k, v in pairs if k in values} == values, "The editor changed envs.key or envs.value")
        return area, text, [k for k, _ in pairs if k in values]

    try:
        bench.step = "Check creation order before using the alphabetical view"
        _, _, original = editor(False)
        check(original == list(values), "The control did not start in creation order")
        bench.step = "Change one value without moving any lines in the alphabetical view"
        area, text, ordered = editor(True)
        check(ordered == sorted(values), "The control did not switch to alphabetical order")
        before = _snapshot(bench, route, [], ["storages"], {})
        area.fill(text.replace("LANGUAGE=English", "LANGUAGE=French"), timeout=timeout())
        save = page.locator(".is-dirty").get_by_role("button", name="Save changes").first
        save.click(timeout=timeout())
        save.wait_for(state="hidden", timeout=timeout())
        after = _snapshot(bench, route, [], ["storages"], {})
        values["LANGUAGE"] = "French"
        # All.php:281-284,1224,1264-1270 and variables/devview.go:72,213 store the sorted
        # display order even when the only change was a value on a different line.
        bench.step = "Switch back to creation order and check the two untouched lines"
        _, _, restored = editor(False)
        check(restored == original, "Saving one value in alphabetical view lost the original envs.order")
        check(not _changed(before, after), "The variable save changed application fields. "
              + _differences(before, after))
    except BrowserError:
        raise CheckFailed("The variable editor did not finish loading or saving") from None


def _includes_row(bench, schedule, container, marker, deadline):
    """Read the test table from a completed local dump without writing to the database."""
    bench.api("PATCH", schedule, 200, {"backup_now": True})

    def finished():
        rows = _executions(bench, schedule)
        if not rows or rows[0]["status"] in ("queued", "pending", "running", "in_progress"):
            return None
        check(len(rows) == 1 and rows[0]["status"] == "success", "The local backup did not succeed")
        return rows[0]

    execution = wait(finished, "the local backup", max(1, deadline - time.monotonic()))
    path = _path(execution, "databases")
    try:
        dump = subprocess.run(["sudo", "-n", "cat", "--", path], capture_output=True, check=True,
                              timeout=max(1, min(5, deadline - time.monotonic())))
        table = subprocess.run(["docker", "exec", "-i", container, "pg_restore", "--data-only",
                                "--table=probe_data", "-f", "-"], input=dump.stdout, capture_output=True,
                               check=True, timeout=max(1, min(6, deadline - time.monotonic())))
    except (OSError, subprocess.SubprocessError):
        raise CheckFailed("Could not read the test table from the backup file") from None
    return marker.encode() in table.stdout.splitlines()


def test_PRCR_13(bench):
    """Back up the default PostgreSQL database after changing its initial name before first start."""
    deadline = time.monotonic() + 85
    where = _location(bench)
    bench.step = "Leave the database selection empty on two local backup schedules"
    container = bench.api("POST", "databases/postgresql", 201, where | dict(
        image=POSTGRES, postgres_db="postgres", instant_deploy=False))["uuid"]
    route = "databases/" + container
    schedules = route + "/backups/"
    options = dict(enabled=True, dump_all=False, save_s3=False, database_backup_retention_amount_locally=3)
    # backup-edit/general.blade.php:76 says an empty selection includes the default database.
    # DatabasesController.php:1274-1276 and databases/backups.go:174-175 fill it only at creation.
    created = _backup(bench, route, frequency="17 2 4 5 *", databases_to_backup="", **options)
    cleared = _backup(bench, route, frequency="37 3 6 8 *", databases_to_backup="postgres", **options)
    bench.api("PATCH", schedules + cleared, 200, {"databases_to_backup": ""})
    before = _snapshot(bench, route, [], ["backups", "storages"], {})
    selection = before["backups"]["databases_to_backup"]
    check(created != cleared and not selection[cleared] and before["resource"]["postgres_db"] == "postgres",
          "The control did not clear the backup database selection")

    bench.step = "Change only the initial database name before the first start"
    reply = bench.api("PATCH", route, 200, {"postgres_db": "shop"})
    after = _snapshot(bench, route, [], ["backups", "storages"], {})
    check(after["resource"]["postgres_db"] == "shop", "The initial database name did not change")
    check(set(after["backups"]["uuid"]) == {created, cleared}, "The name change removed a backup schedule")
    warned = any("backup" in str(reply.get(key, "")).lower() for key in ("warning", "warnings", "message"))

    bench.step = "Start PostgreSQL and put a test row only in the new default database"
    bench.api("POST", route + "/start", 200, {})

    def ready():
        state = (inspect(container) or {}).get("State", {})
        return (state.get("Health", {}).get("Status") == "healthy"
                and bench.api("GET", route)["status"].startswith("running"))

    wait(ready, "healthy PostgreSQL with running status", max(1, min(53, deadline - time.monotonic())))
    check(_query(container, "postgresql", "SELECT current_database()") == "shop",
          "The running container did not use the new default database")
    marker = name()
    _write_row(container, "postgresql", marker=marker)
    bench.step = "Check that the schedule cleared by an edit backs up the new database"
    check(_includes_row(bench, schedules + cleared, container, marker, deadline),
          "The control backup is missing the new database's test row")
    bench.step = "Check the successful backup whose database selection was empty from creation"
    included = _includes_row(bench, schedules + created, container, marker, deadline)
    check(included or warned,
          "Changing the initial database left a successful backup without the new database's row. "
          "backups.databases_to_backup, " + _differences(before, after))
