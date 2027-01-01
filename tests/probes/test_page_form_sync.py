"""Compare dashboard edits, API edits, validation, clearing and unchanged saves."""
from ..bench import check, wait
from ..running import host
from .test_page_forms import field, settle, text, visit
from .test_page_settings import button, dialog, resource, save_bar, stable


def _compare(bench, page, path, route, key, label, values, *, parent=None, restore=False,
             networking=False, autosave=False, dashboard_clear_only=False):
    dashboard, api, invalid = values
    problems = []

    def read():
        row = bench.api("GET", route)
        return row[parent] if parent else row

    def patch(value):
        response = bench.http.patch(route, json={key: value})
        accepted = response.status_code in (200, 201, 204)
        check(accepted or response.status_code in (400, 409, 422),
              f"API update returned HTTP {response.status_code}")
        return accepted

    def record(before, after, stage, *, edited=True, timestamps=False):
        if not timestamps:
            before, after = stable(before), stable(after)
        changed = sorted(name for name in before.keys() | after.keys()
                         if (not edited or name != key) and
                         (before.get(name) != after.get(name) or (name in before) != (name in after)))
        if changed:
            problems.append(stage + " changed " + ", ".join(changed))

    def open_field():
        visit(bench, page, path)
        scope = None
        if networking:
            button(page, "Edit networking").click(timeout=5000)
            scope = dialog(page, "Networking")
        control = field(page, label, scope)
        check(control.is_editable(), f"The {label} field is not editable")
        return control

    def submit(control, value):
        control.fill(text(value), timeout=5000)
        control.press("Tab", timeout=5000)
        if networking:
            button(dialog(page, "Networking"), "Save").click(timeout=5000)
        elif not autosave:
            save_bar(page)
        settle(page)

    original = read()
    check(key in original, f"The API does not expose {key}")
    control = open_field()

    try:
        bench.step = f"Save {label} on the dashboard and read the API"
        submit(control, dashboard)
        wait(lambda: text(read().get(key)) == text(dashboard), f"the dashboard value of {label} in the API", 10)
        record(original, read(), "Dashboard save")

        bench.step = f"Save {label} through the API and reload the dashboard"
        before = read()
        check(patch(api), f"The API refused a valid {label}")
        current = read()
        check(text(current.get(key)) == text(api), f"The API did not save the valid {label}")
        record(before, current, "API save")
        control = open_field()
        if control.input_value() != text(api):
            problems.append("The dashboard did not reload the API value")

        bench.step = f"Compare invalid {label} input"
        submit(control, invalid)
        after_ui = read()
        record(current, after_ui, "Invalid dashboard save")
        if after_ui.get(key) != current[key]:
            check(patch(api), "Could not restore the field after the invalid dashboard save")
        before_api = read()
        accepted = patch(invalid)
        after_api = read()
        record(before_api, after_api, "Invalid API save")
        if (after_ui.get(key) != current[key]) != accepted or after_ui.get(key) != after_api.get(key):
            problems.append("The dashboard and API disagree on invalid input")
        if after_api.get(key) != before_api.get(key):
            check(patch(api), "Could not restore the field after the invalid API save")

        control = open_field()
        bench.step = f"Clear {label} on the dashboard and through the API"
        before_clear = read()
        submit(control, "")
        cleared_ui = read()
        record(before_clear, cleared_ui, "Dashboard clear")
        if dashboard_clear_only:
            if cleared_ui.get(key) != before_clear.get(key):
                problems.append("The dashboard cleared a required field")
        else:
            if cleared_ui.get(key) != before_clear.get(key):
                check(patch(api), "Could not restore the field before the API clear")
            before_api = read()
            accepted = patch(None)
            cleared_api = read()
            record(before_api, cleared_api, "API clear")
            if (cleared_ui.get(key) != before_clear.get(key)) != accepted or cleared_ui.get(key) != cleared_api.get(key):
                problems.append("The dashboard and API disagree on clearing the field")

        open_field()
        bench.step = f"Check an unchanged {label} on the dashboard and in the API"
        unchanged = read()
        # The networking dialog has a Save button even when the form is clean.
        if networking:
            button(dialog(page, "Networking"), "Save").click(timeout=5000)
            settle(page)
        record(unchanged, read(), "Unchanged dashboard save", edited=False, timestamps=True)
        before_api = read()
        if not patch(before_api.get(key)):
            problems.append("The API refused its current value")
        record(before_api, read(), "Unchanged API save", edited=False, timestamps=True)
    finally:
        if restore and read().get(key) != original[key]:
            check(patch(original[key]), f"Could not restore the original {label}")

    check(not problems, ". ".join(problems))


def _application(bench, page, section, key, label, values, **form_options):
    path, route = resource(bench)
    if section == "/healthcheck":
        bench.api("PATCH", route, 200, {"health_check_enabled": True, "health_check_type": "http"})
    if key == "limits_memory_swap":
        bench.api("PATCH", route, 200, {"limits_memory": "256m"})
    _compare(bench, page, path + section, route, key, label, values, **form_options)


def _server(bench, page, key, label, values):
    server = host(bench)
    _compare(bench, page, f"/server/{server}/advanced", f"servers/{server}", key, label, values,
             parent="settings", restore=True)


def test_PRPF_01(bench, page):
    """Compare application port mappings in the general form and API."""
    _application(bench, page, "", "ports_mappings", "Port mappings",
                 ("24181:80", "24182:80", "missing-container-port"), networking=True)


def test_PRPF_02(bench, page):
    """Compare application network aliases in the general form and API."""
    _application(bench, page, "", "custom_network_aliases", "Network aliases",
                 ("bench-alias-a", "bench-alias-b", "invalid alias"), networking=True)


def test_PRPF_03(bench, page):
    """Compare the stop grace period in application advanced settings and the API."""
    _application(bench, page, "/advanced", "stop_grace_period", "Stop grace period (seconds)", (17, 23, -1),
                 parent="settings", autosave=True)


def test_PRPF_04(bench, page):
    """Compare the restart limit in application advanced settings and the API."""
    _application(bench, page, "/advanced", "max_restart_count", "Max restart count", (4, 7, -1), autosave=True)


def test_PRPF_05(bench, page):
    """Compare the application health check response code in the form and API."""
    _application(bench, page, "/healthcheck", "health_check_return_code", "Expected code", (204, 401, 999))


def test_PRPF_06(bench, page):
    """Compare application health check retries in the form and API."""
    _application(bench, page, "/healthcheck", "health_check_retries", "Retries", (7, 9, -1))


def test_PRPF_07(bench, page):
    """Compare the application health check timeout in the form and API."""
    _application(bench, page, "/healthcheck", "health_check_timeout", "Timeout (seconds)", (12, 15, -1))


def test_PRPF_08(bench, page):
    """Compare the application memory and swap limit in the form and API."""
    _application(bench, page, "/resource-limits", "limits_memory_swap", "Memory and swap limit",
                 ("768m", "896m", "plenty"))


def test_PRPF_09(bench, page):
    """Compare the initial PostgreSQL database name in the form and API."""
    path, route = resource(bench, database=True)
    _compare(bench, page, path, route, "postgres_db", "Initial database", ("bench_first", "bench_second", "bad/name"),
             dashboard_clear_only=True)


def test_PRPF_10(bench, page):
    """Save PostgreSQL port mappings in the dashboard and check the API write limitation."""
    path, route = resource(bench, database=True)
    visit(bench, page, path)
    field(page, "Port mappings").fill("24191:5432", timeout=5000)
    save_bar(page)
    wait(lambda: bench.api("GET", route).get("ports_mappings") == "24191:5432",
         "the dashboard port mapping in the API", 10)
    bench.step = "Check that the API refuses a PostgreSQL port mapping update"
    response = bench.http.patch(route, json={"ports_mappings": "24192:5432"})
    check(response.status_code in (400, 422), f"Expected API validation refusal, got HTTP {response.status_code}")
    check(bench.api("GET", route).get("ports_mappings") == "24191:5432",
          "The refused API request changed the PostgreSQL port mapping")


def test_PRPF_11(bench, page):
    """Compare the server deployment queue limit in advanced settings and the API."""
    _server(bench, page, "deployment_queue_limit", "Queue limit", (13, 17, 0))


def test_PRPF_12(bench, page):
    """Compare the server disk notification interval in advanced settings and the API."""
    _server(bench, page, "server_disk_usage_notification_interval_hours", "Notification interval (hours)", (7, 9, 721))
