"""Change settings in the dashboard forms, reload, and compare with the API."""
import re

from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import check, name, wait
from ..deployment import encoded
from ..running import host

COMPOSE = """services:
  web:
    image: nginx:1.29.4-alpine
"""


def fixture(bench):
    """Create one stopped resource of each kind once for the job."""
    if not hasattr(bench, "form_routes"):
        server = host(bench)
        bench.step = "Create the stopped resources"
        project = bench.api("POST", "projects", 201, {"name": name()})["uuid"]
        env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
        where = dict(project_uuid=project, environment_uuid=env, server_uuid=server)
        app = bench.api("POST", "applications/dockerimage", 201, where | dict(
            name=name(), docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine",
            ports_exposes="80", autogenerate_domain=False))["uuid"]
        database = bench.api("POST", "databases/postgresql", 201, where | dict(
            name=name(), image="postgres:15.15-alpine"))["uuid"]
        service = bench.api("POST", "services", 201, where | dict(
            name=name(), docker_compose_raw=encoded(COMPOSE)))["uuid"]
        base = f"/project/{project}/environment/{env}"
        bench.form_routes = dict(
            project=(f"/project/{project}/edit", f"projects/{project}"),
            environment=(f"{base}/edit", f"projects/{project}/{env}"),
            application=(f"{base}/application/{app}", f"applications/{app}"),
            database=(f"{base}/database/{database}", f"databases/{database}"),
            service=(f"{base}/service/{service}", f"services/{service}"),
            server=(f"/server/{server}", f"servers/{server}"))
    return bench.form_routes


def settle(page):
    try:
        page.wait_for_load_state("networkidle", timeout=4000)
    except BrowserTimeout:
        pass  # Live updates can keep the connection busy.


def visit(bench, page, path):
    bench.step = "Open the form"
    reply = page.goto(path)
    check(reply is not None and reply.status == 200, "The form page does not answer HTTP 200")
    settle(page)


def shown(locator, what):
    wait(lambda: locator.count() > 0 and locator.first.is_visible(), what, 30)
    return locator.first


def field(page, label, scope=None):
    pattern = re.compile(rf"^\s*{re.escape(label)}\s*\*?\s*$")
    found = (scope or page).get_by_label(pattern).filter(visible=True)
    return shown(found, f"the field {label}")


def save(bench, page):
    bench.step = "Save the form"
    button = page.locator(".is-dirty").get_by_role("button", name="Save changes")
    shown(button, "the button to save the changes").click()


def text(value):
    return "" if value is None else str(value)


def saved(bench, route, expected, before, kept, part=None):
    """Wait for the new values in the API and compare the fields that were not edited."""
    def read():
        row = bench.api("GET", route)
        return row[part] if part else row

    bench.step = "Read the saved values from the API"
    wait(lambda: all(text(read().get(key)) == value for key, value in expected.items()),
         "the new value of " + ", ".join(expected) + " in the API", 30)
    after = read()
    changed = [key for key in kept if text(after.get(key)) != text(before.get(key))]
    spaces = [key for key in changed if text(after.get(key)).split() == text(before.get(key)).split()]
    check(not changed, "Fields changed without an edit: " + ", ".join(
        key + (" (only spaces or line ends)" if key in spaces else "") for key in changed))


def edit(bench, page, path, route, inputs, expected, kept, part=None):
    """Fill the labelled fields, save, check the API and check the fields after a reload."""
    bench.step = "Read the values before the edit"
    before = bench.api("GET", route)
    before = before[part] if part else before
    visit(bench, page, path)
    for label, value in inputs.items():
        bench.step = f"Fill the field {label}"
        field(page, label).fill(value)
    save(bench, page)
    saved(bench, route, expected, before, kept, part)
    visit(bench, page, path)
    bench.step = "Read the fields after a reload"
    for label, value in inputs.items():
        wait(lambda: field(page, label).input_value() == value, f"the saved value in the field {label}", 30)


def test_PRFM_01(bench, page):
    """Save the description of an application and keep its other general settings."""
    path, route = fixture(bench)["application"]
    value = name()
    edit(bench, page, path, route, {"Description": value}, {"description": value},
         ["name", "ports_exposes", "docker_registry_image_name", "docker_registry_image_tag"])


def test_PRFM_02(bench, page):
    """Keep an emptied application description empty."""
    path, route = fixture(bench)["application"]
    bench.step = "Set a description"
    bench.api("PATCH", route, 200, {"description": "prfm before"})
    edit(bench, page, path, route, {"Description": ""}, {"description": ""}, ["name", "ports_exposes"])


def test_PRFM_03(bench, page):
    """Save the healthcheck path and interval of an application."""
    path, route = fixture(bench)["application"]
    edit(bench, page, path + "/healthcheck", route, {"Path": "/prfm-health", "Interval (seconds)": "17"},
         {"health_check_path": "/prfm-health", "health_check_interval": "17"},
         ["health_check_timeout", "health_check_retries", "health_check_start_period", "health_check_host"])


def test_PRFM_04(bench, page):
    """Save a memory limit and CPU number zero as the CPU set of an application."""
    path, route = fixture(bench)["application"]
    edit(bench, page, path + "/resource-limits", route, {"Memory limit": "256m", "CPU set": "0"},
         {"limits_memory": "256m", "limits_cpuset": "0"},
         ["limits_cpus", "limits_memory_swap", "limits_memory_reservation", "limits_cpu_shares"])


def test_PRFM_05(bench, page):
    """Show an error for an invalid memory limit and do not save it."""
    path, route = fixture(bench)["application"]
    before = bench.api("GET", route)["limits_memory"]
    visit(bench, page, path + "/resource-limits")
    field(page, "Memory limit").fill("plenty")
    save(bench, page)
    bench.step = "Wait for the validation message"
    shown(page.get_by_text(re.compile("Maximum Memory Limit must be")), "a memory limit error")
    check(bench.api("GET", route)["limits_memory"] == before, "The invalid memory limit was saved")


def variables(bench, route):
    return {row["key"]: row for row in bench.api("GET", route + "/envs") if not row.get("is_preview")}


def developer_view(bench, page, path, lines):
    """Append lines in the developer view and save them."""
    visit(bench, page, path + "/environment-variables")
    bench.step = "Open the developer view"
    shown(page.get_by_role("button", name="Developer view"), "the developer view button").click()
    area = field(page, "Production")
    wait(lambda: "PRFM_" in area.input_value(), "the variables in the developer view", 30)
    bench.step = "Add lines in the developer view"
    area.fill(area.input_value().rstrip("\n") + "\n" + lines)
    save(bench, page)


def test_PRFM_06(bench, page):
    """Keep all lines of a quoted multiline value typed in the developer view."""
    path, route = fixture(bench)["application"]
    bench.step = "Create a variable"
    bench.api("POST", route + "/envs", 201, {"key": "PRFM_FIRST_" + name()[-6:].upper(), "value": "x"})
    key = "PRFM_TYPED_" + name()[-6:].upper()
    sentinel = key + "_END"
    developer_view(bench, page, path, f'{sentinel}=done\n{key}="first line\nsecond line"')
    bench.step = "Read the variables after the save"
    wait(lambda: sentinel in variables(bench, route), "the saved developer view", 30)
    row = variables(bench, route).get(key)
    check(row is None or row["value"] == "first line\nsecond line",
          "The developer view saved a multiline value without all its lines")


def test_PRFM_07(bench, page):
    """Keep multiline and literal variables when the developer view is saved."""
    path, route = fixture(bench)["application"]
    suffix = name()[-6:].upper()
    multi, literal, added = "PRFM_MULTI_" + suffix, "PRFM_LITERAL_" + suffix, "PRFM_ADDED_" + suffix
    bench.step = "Create the variables"
    bench.api("POST", route + "/envs", 201,
              {"key": multi, "value": "one\ntwo", "is_multiline": True, "comment": "prfm note"})
    bench.api("POST", route + "/envs", 201, {"key": literal, "value": "$HOME #1", "is_literal": True})
    developer_view(bench, page, path, added + "=yes")
    bench.step = "Read the variables after the save"
    wait(lambda: added in variables(bench, route), "the added variable", 30)
    rows = variables(bench, route)
    check(rows.get(multi, {}).get("value") == "one\ntwo" and rows[multi].get("is_multiline") is True,
          "The multiline variable changed")
    check(rows[multi].get("comment") == "prfm note", "The variable comment changed")
    check(rows.get(literal, {}).get("value") == "$HOME #1" and rows[literal].get("is_literal") is True,
          "The literal variable changed")


def task(bench, page):
    """Create a disabled task and open its form."""
    path, route = fixture(bench)["application"]
    title = name()
    bench.step = "Create a disabled scheduled task"
    tasks = route + "/scheduled-tasks"
    uuid = bench.api("POST", tasks, 201,
                     dict(name=title, command="true", frequency="@daily", enabled=False, timeout=120))["uuid"]

    def read():
        return next(row for row in bench.api("GET", tasks) if row["uuid"] == uuid)

    visit(bench, page, path + "/scheduled-tasks")
    bench.step = "Open the scheduled task"
    shown(page.get_by_text(title, exact=True), "the task in the list").click()
    dialog = shown(page.get_by_role("dialog", name="Edit scheduled task"), "the task dialog")
    return read, dialog


def test_PRFM_08(bench, page):
    """Save the command of a disabled scheduled task and keep it disabled."""
    read, dialog = task(bench, page)
    before = read()
    bench.step = "Change the command"
    field(page, "Command", dialog).fill("echo prfm")
    save(bench, page)
    wait(lambda: read()["command"] == "echo prfm", "the new task command in the API", 30)
    after = read()
    changed = [key for key in ("name", "frequency", "enabled", "timeout") if after.get(key) != before.get(key)]
    check(not changed, "Fields changed without an edit: " + ", ".join(changed))


def test_PRFM_09(bench, page):
    """Show an error for an invalid task schedule and do not save it."""
    read, dialog = task(bench, page)
    bench.step = "Enter an invalid schedule"
    field(page, "Schedule", dialog).fill("sometimes")
    save(bench, page)
    bench.step = "Wait for the validation message"
    shown(page.get_by_text(re.compile("Invalid Cron")), "a schedule error")
    check(read()["frequency"] == "@daily", "The invalid schedule was saved")


def test_PRFM_10(bench, page):
    """Save the description of a database and keep its image and credentials."""
    path, route = fixture(bench)["database"]
    value = name()
    edit(bench, page, path, route, {"Description": value}, {"description": value},
         ["name", "image", "postgres_user", "postgres_password", "postgres_db"])


def test_PRFM_11(bench, page):
    """Save the description of a service and keep its name and Compose file."""
    path, route = fixture(bench)["service"]
    value = name()
    edit(bench, page, path, route, {"Description": value}, {"description": value},
         ["name", "docker_compose_raw"])


def test_PRFM_12(bench, page):
    """Save the deployment timeout of a server and keep its build limits."""
    path, route = fixture(bench)["server"]
    edit(bench, page, path + "/advanced", route, {"Deployment timeout": "4321"}, {"dynamic_timeout": "4321"},
         ["concurrent_builds", "deployment_queue_limit", "server_disk_usage_notification_threshold"], "settings")


def test_PRFM_13(bench, page):
    """Save the descriptions of a project and its environment."""
    for kind in ("project", "environment"):
        path, route = fixture(bench)[kind]
        value = name()
        edit(bench, page, path, route, {"Description": value}, {"description": value}, ["name"])


def test_PRFM_14(bench, page):
    """Save the description of the team and keep its name."""
    host(bench)
    value = name()
    edit(bench, page, "/team", "teams/current", {"Description": value}, {"description": value}, ["name"])


def test_PRFM_15(bench, page):
    """Return the shell setting of a scheduled task to its first state after two changes."""
    read, dialog = task(bench, page)
    before = read()
    box = shown(dialog.get_by_role("checkbox", name="Run in a shell", exact=True), "the shell checkbox")
    for wanted in (not before["use_shell"], before["use_shell"]):
        bench.step = "Change the shell checkbox and save"
        wait(box.is_enabled, "an enabled checkbox", 30)
        box.click()
        save(bench, page)
        wait(lambda: bool(read()["use_shell"]) is bool(wanted), "the changed shell setting in the API", 30)
    after = read()
    changed = [key for key in ("name", "command", "frequency", "enabled") if after.get(key) != before.get(key)]
    check(not changed, "Fields changed without an edit: " + ", ".join(changed))
