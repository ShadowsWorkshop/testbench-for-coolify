"""Compare dashboard edits, API edits, validation, clearing and unchanged saves."""
import json
import re
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError

from ..bench import check, docker, name, wait
from ..running import host
from .test_page_forms import field, settle, text, visit
from .test_page_settings import button, dialog, resource, save_bar, stable


def _destination_changes(before, after, path="destination"):
    if isinstance(before, dict) and isinstance(after, dict):
        before, after = stable(before), stable(after)
        return [changed for key in sorted(before.keys() | after.keys())
                for changed in (
                    _destination_changes(before[key], after[key], f"{path}.{key}")
                    if key in before and key in after else [f"{path}.{key}"]
                )]
    return [path] if before != after else []


def _docker_result(key, value):
    probes = {
        ("health_check_retries", "-1"): ["--health-cmd", "true", "--health-retries=-1"],
        ("health_check_timeout", "-1"): ["--health-cmd", "true", "--health-timeout=-1s"],
        ("limits_memory_swap", "plenty"): ["--memory=256m", "--memory-swap=plenty"],
        ("limits_memory_swap", "0"): ["--memory=256m", "--memory-swap=0"],
        ("limits_memory_swap", ""): ["--memory=256m"],
    }
    options = probes.get((key, text(value)))
    if options is None:
        return "Docker check unavailable for the saved result"
    container = name()
    try:
        image = docker("inspect", "--type=container", "--format={{.Image}}", "coolify")
    except (CalledProcessError, TimeoutExpired):
        return "Docker check could not read the fixture image"
    try:
        docker("create", "--name", container, *options, image, logs=True)
    except CalledProcessError as error:
        message = (error.output or "").casefold()
        if any(fragment in message for fragment in ("invalid", "negative", "must be", "cannot be", "less than")):
            return "Docker create rejected the option"
        return "Docker create failed without a recognized option error"
    except TimeoutExpired:
        return "Docker create timed out"
    try:
        if key == "limits_memory_swap" and text(value) in ("", "0"):
            swap = docker("inspect", "--format={{.HostConfig.MemorySwap}}", container)
            if swap == str(512 * 1024 ** 2):
                return "Docker used its default combined memory and swap limit"
            if swap == "0":
                return "Docker stored no explicit combined memory and swap limit"
        return "Docker create accepted the option"
    finally:
        docker("rm", "-v", container)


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

    def record(before, after, stage, *, edited=True):
        before, after = stable(before), stable(after)
        old_dest, new_dest = before.pop("destination", None), after.pop("destination", None)
        # The nested server projection changes independently of a port-mapping save.
        destination = [] if key == "ports_mappings" and networking else _destination_changes(old_dest, new_dest)
        ignored = {key} if edited else set()
        if edited and key == "postgres_db" and before.get(key) != after.get(key):
            ignored.update(("config_hash", "internal_db_url"))
        changed = sorted(name for name in before.keys() | after.keys()
                         if name not in ignored and
                         (before.get(name) != after.get(name) or (name in before) != (name in after)))
        if changed or destination:
            problems.append(stage + " changed " + ", ".join(changed + destination))

    def disagreement(stage, ui_saved, accepted, api_saved, ui_value, api_value):
        if ui_saved == accepted and ui_value == api_value:
            return
        ui = "dashboard saved" if ui_saved else "dashboard kept original"
        public = ("API saved" if api_saved else "API accepted without change") if accepted else "API refused"
        observations = [ui, public]
        if key in ("health_check_retries", "health_check_timeout", "limits_memory_swap"):
            if ui_saved:
                observations.append("dashboard result: " + _docker_result(key, ui_value))
            if api_saved:
                observations.append("API result: " + _docker_result(key, api_value))
        problems.append(stage + " (" + ", ".join(observations) + ")")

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
        disagreement("Invalid input differs", after_ui.get(key) != current[key], accepted,
                     after_api.get(key) != before_api.get(key), after_ui.get(key), after_api.get(key))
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
            disagreement("Clear differs", cleared_ui.get(key) != before_clear.get(key), accepted,
                         cleared_api.get(key) != before_api.get(key), cleared_ui.get(key), cleared_api.get(key))

        open_field()
        bench.step = f"Check an unchanged {label} on the dashboard and in the API"
        unchanged = read()
        # The networking dialog has a Save button even when the form is clean.
        if networking:
            button(dialog(page, "Networking"), "Save").click(timeout=5000)
            settle(page)
        record(unchanged, read(), "Unchanged dashboard save", edited=False)
        before_api = read()
        if not patch(before_api.get(key)):
            problems.append("The API refused its current value")
        record(before_api, read(), "Unchanged API save", edited=False)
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


def _network_submit(request, path):
    if request.method != "POST":
        return False
    target = urlsplit(request.url).path
    if target == path + "/general":
        return True
    if not re.fullmatch(r"/livewire(?:-[a-z0-9]+)?/update", target):
        return False
    payload = request.post_data_json
    return isinstance(payload, dict) and any(
        call.get("method") == "submit"
        for component in payload.get("components", [])
        for call in component.get("calls", [])
    )


def _network_message(page, modal, confirmation):
    notices = page.get_by_role("region", name="Notifications")
    success = notices.get_by_text("Application settings updated!", exact=True).filter(visible=True)
    inline = modal.locator(".text-red-500.label-text-alt:visible")
    errors = notices.get_by_role("alert").filter(visible=True)
    if confirmation or page.get_by_role("dialog").filter(
            has_text=re.compile(r"domain conflict|confirm|continue with", re.I)).filter(visible=True).count():
        return "confirmation"
    if inline.count():
        return "validation error"
    if success.count():
        return "success"
    if errors.count():
        return "error"
    if notices.get_by_role("status").filter(visible=True).count():
        return "other notice"
    return "none"


def _clear_networking(bench, page, case, label, key, initial):
    path, route = resource(bench)
    bench.api("PATCH", route, 200, {key: initial})
    before = bench.api("GET", route).get(key)
    check(before not in (None, "", [], "[]"), "The fixture field was not saved")

    def open_form():
        visit(bench, page, path)
        button(page, "Edit networking").click(timeout=5000)
        return dialog(page, "Networking")

    modal = open_form()
    control = field(page, label, modal)
    check(control.input_value(timeout=5000) == initial, "Networking did not show the saved fixture value")
    control.press("ControlOrMeta+a", timeout=5000)
    control.press("Backspace", timeout=5000)
    check(control.input_value(timeout=5000) == "", "The browser did not clear the input")
    bench.step = "Save the empty Networking field"
    sent = []
    confirmation = []
    status = None

    def capture(request):
        if _network_submit(request, path):
            sent.append(True)

    def dismiss(prompt):
        confirmation.append(True)
        prompt.dismiss()

    page.on("request", capture)
    page.on("dialog", dismiss)
    try:
        save = modal.get_by_role("button", name="Save", exact=True).filter(visible=True)
        offered = save.count() == 1 and save.is_enabled()
        if offered:
            try:
                with page.expect_response(lambda reply: _network_submit(reply.request, path), timeout=9000) as pending:
                    save.click(timeout=5000)
                status = pending.value.status
            except BrowserError:
                pass  # The request and page state below also diagnose a missing response.
        settle(page)
        message = _network_message(page, modal, confirmation)
        dialog_state = "open" if modal.count() and modal.is_visible() else "closed"
    finally:
        page.remove_listener("request", capture)
        page.remove_listener("dialog", dismiss)

    bench.step = "Reload Networking and check the saved field"
    modal = open_form()
    reloaded = field(page, label, modal).input_value(timeout=5000)
    saved = bench.api("GET", route)
    value = saved.get(key)
    observation = {
        "save": "available" if offered else "unavailable",
        "request": "sent" if sent else "not sent",
        "response": f"HTTP {status}" if status is not None else "none",
        "message": message,
        "dialog": dialog_state,
        "field after reload": "empty" if reloaded == "" else "original" if reloaded == initial else "other",
        "API value": ("missing" if key not in saved else "empty" if value in (None, "", [], "[]")
                      else "original" if value == before else "other"),
    }
    Path(f"results/{case}-networking.json").write_text(json.dumps(observation) + "\n")
    check(sent and status is not None and 200 <= status < 300 and
          observation["field after reload"] == "empty" and observation["API value"] == "empty",
          ". ".join(f"{label} {result}" for label, result in observation.items()))


def test_PRPF_27(bench, page):
    """Clear a saved application port mapping from the Networking dialog."""
    _clear_networking(bench, page, "PRPF-27", "Port mappings", "ports_mappings", "24182:80")


def test_PRPF_28(bench, page):
    """Clear a saved application network alias from the Networking dialog."""
    _clear_networking(bench, page, "PRPF-28", "Network aliases", "custom_network_aliases", "bench-network-alias")
