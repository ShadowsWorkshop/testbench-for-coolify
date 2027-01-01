"""Exercise dashboard page boundaries and user-visible error handling."""
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from time import monotonic
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from ..bench import check, docker, name, open_screen, wait
from ..deployment import containers, encoded, queue
from ..running import host
from .test_image_reports import quoted, row_id, sql
from .test_page_forms import field, save, settle, shown, variables

IMAGE = "nginx"
TAG = "1.29.4-alpine"


def opened(page, path):
    open_screen(page, path)
    settle(page)


def button(page, title):
    options = {"exact": True} if isinstance(title, str) else {}
    return shown(page.get_by_role("button", name=title, **options).filter(visible=True), "the expected button")


@contextmanager
def project_resources(bench):
    server = host(bench)
    project = bench.project()
    routes = []
    try:
        env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
        path = f"/project/{project}/environment/{env}"

        def app(title=None, *, dockerfile=False, workload=False):
            kind = "dockerfile" if dockerfile else "dockerimage"
            data = dict(project_uuid=project, environment_uuid=env, server_uuid=server,
                        name=title or name(), autogenerate_domain=False)
            if dockerfile:
                data.update(dockerfile=encoded("FROM nginx:1.29.4-alpine\nEXPOSE 80\n"), ports_exposes="80")
            else:
                data.update(docker_registry_image_name="localhost:5000/testbench" if workload else IMAGE,
                            docker_registry_image_tag="1" if workload else TAG, ports_exposes="8080" if workload else "80")
            uuid = bench.api("POST", "applications/" + kind, 201, data)["uuid"]
            route = "applications/" + uuid
            routes.append(route)
            return route, f"{path}/application/{uuid}"

        yield path, app
    finally:
        for route in routes:
            if bench.http.get(route).status_code == 200:
                bench.api("DELETE", route)
            bench.api("GET", route, 404)
            uuid = route.split("/")[-1]
            wait(lambda: not docker("ps", "-aq", "--filter", f"name={uuid}"),
                 "fixture container cleanup", 12)
        bench.api("DELETE", "projects/" + project)
        bench.api("GET", "projects/" + project, 404)


def test_PRFP_39(bench, page, capsys):
    """Filter team deployment history from page two and return the matching first page."""
    with project_resources(bench) as (_, app):
        label = name()
        route, path = app(label)
        app_id = row_id("applications", route.split("/")[-1])
        ids = [name() for _ in range(12)]
        unrelated = name()
        fixture_labels = {uuid: f"{index:02}" for index, uuid in enumerate(ids, 1)}
        fixture_labels[unrelated] = "unrelated"
        values = []
        now = datetime.now(timezone.utc)
        for i, uuid in enumerate(fixture_labels):
            status = "failed" if i in (0, 11) else "finished"
            timestamp = quoted((now - timedelta(minutes=30 - i)).strftime("%Y-%m-%d %H:%M:%S"))
            title = name() if uuid == unrelated else label
            values.append(f"({quoted(str(app_id))},{quoted(uuid)},{quoted(title)},"
                          f"{quoted(path + '/deployment/' + uuid)},{quoted(status)},{timestamp},{timestamp})")
        bench.step = "Seed 12 matching deployment rows and one unrelated search result"
        sql("INSERT INTO application_deployment_queues (application_id,deployment_uuid,application_name,"
            "deployment_url,status,created_at,finished_at) VALUES " + ",".join(values))

        def visible_records():
            hrefs = page.locator('a.dashboard-deployment-table-grid').filter(visible=True).evaluate_all(
                "(links) => links.map(link => link.getAttribute('href'))")
            return [fixture_labels.get(urlsplit(href or "").path.rsplit("/", 1)[-1], "other") for href in hrefs]

        def expect_records(stage, expected):
            actual = []

            def matches():
                actual[:] = visible_records()
                return actual == expected

            try:
                wait(matches, f"{stage} to list {', '.join(expected)}", 30)
            finally:
                with capsys.disabled():
                    print(f"{stage}: {', '.join(actual) or '(none)'}", flush=True)

        try:
            for uuid in (ids[0], ids[-1]):
                check(bench.api("GET", "deployments/" + uuid)["status"] == "failed",
                      "The fixture deployment is missing from the API")
            bench.step = "Find the application in team deployments and go to page two"
            opened(page, "/deployments")
            size = button(page, "Items per page")
            if not re.match(r"^10\b", size.inner_text().strip()):
                size.click()
                shown(page.get_by_role("option", name="10", exact=True), "the ten-item page size").click()
            wait(lambda: "unrelated" in visible_records(), "the unfiltered sentinel deployment", 30)
            with capsys.disabled():
                print(f"Unfiltered page one: {', '.join(visible_records())}", flush=True)
            search = shown(page.get_by_role("searchbox", name="Search deployments"), "the deployment search")
            search.fill(label)
            expect_records("Searched page one", [fixture_labels[uuid] for uuid in reversed(ids[2:])])
            button(page, "Next page").click()
            expect_records("Searched page two", ["02", "01"])
            bench.step = "Filter failed deployments and check that pagination resets"
            button(page, "All statuses").click()
            shown(page.get_by_role("option", name="Failed", exact=True).filter(visible=True), "the Failed filter").click()
            expect_records("Filtered page one", ["12", "01"])
        finally:
            sql("DELETE FROM application_deployment_queues WHERE deployment_uuid IN (" +
                ",".join(quoted(item) for item in fixture_labels) + ")")


def test_PRFP_40(bench, page):
    """Sort a paged resource list and find a resource from the other page by name."""
    with project_resources(bench) as (path, app):
        prefix = name()
        labels = [f"{prefix}-{i:02}" for i in range(12)]
        bench.step = "Create 12 stopped applications in one environment"
        links = {label: app(label)[1] for label in reversed(labels)}

        def listed(label):
            return page.get_by_role("link", name=label, exact=True).filter(visible=True)

        opened(page, path)
        bench.step = "Sort resources by name and find the first page"
        sort = page.get_by_role("button", name=re.compile(r"^Sort by resource"), exact=False).filter(visible=True)
        if not sort.count():
            button(page, "Table view").click()
        ascending = shown(sort, "the resource sort control")
        if "sorted ascending" not in (ascending.get_attribute("aria-label") or ""):
            ascending.click()
        shown(listed(labels[0]), "the first resource")
        button(page, "Next page").click()
        shown(listed(labels[-1]), "the resource on page two")
        bench.step = "Search from page two for the first resource"
        search = shown(page.get_by_placeholder("Search resources", exact=True), "the resource search")
        search.fill(labels[0])
        result = shown(listed(labels[0]), "the exact resource search result")
        check(not listed(labels[-1]).count(), "The search kept a nonmatching resource")
        result.click()
        page.wait_for_url(lambda url: urlsplit(url).path == links[labels[0]], timeout=12000)


def put_variables(bench, route, keys):
    for key in keys:
        bench.api("POST", route + "/envs", 201,
                  {"key": key, "value": "fixture", "is_runtime": True, "is_buildtime": False})


def test_PRFP_41(bench, page):
    """Reset variable pagination when searching for a key from another page."""
    with project_resources(bench) as (_, app):
        route, path = app(dockerfile=True)
        keys = [f"BENCH_LIST_{i:02}" for i in range(12)]
        put_variables(bench, route, reversed(keys))
        bench.step = "Sort environment variables by name and go to the next page"
        opened(page, path + "/environment-variables")
        sort = shown(page.get_by_role("button", name=re.compile(r"^Sort by name")).filter(visible=True),
                     "the environment variable sort control")
        if "sorted ascending" not in (sort.get_attribute("aria-label") or ""):
            sort.click()
        shown(page.get_by_text(keys[0], exact=True).filter(visible=True), "the first variable on page one")
        button(page, "Next page").click()
        shown(page.get_by_text(keys[-1], exact=True).filter(visible=True), "a variable on page two")
        bench.step = "Search from page two for the first variable"
        search = shown(page.get_by_placeholder("Search environment variables"), "the variable search")
        search.fill(keys[0])
        shown(page.get_by_text(keys[0], exact=True).filter(visible=True), "the matching variable after searching")
        check(keys[0] in variables(bench, route), "The matching variable is missing in the API")


def test_PRFP_42(bench, page):
    """Apply a bulk availability change when a selected variable was removed in another session."""
    with project_resources(bench) as (_, app):
        route, path = app(dockerfile=True)
        keep, gone, untouched = "BENCH_SELECTED", "BENCH_REMOVED", "BENCH_UNSELECTED"
        put_variables(bench, route, (keep, gone, untouched))
        production = variables(bench, route)
        opened(page, path + "/environment-variables")
        bench.step = "Select two production variables for a bulk update"
        for key in (keep, gone):
            variable_id = row_id("environment_variables", production[key]["uuid"])
            checkbox = page.locator(f'[data-env-select-id="{variable_id}"]')
            shown(checkbox, "the production variable selection").check()
        bench.api("DELETE", f'{route}/envs/{production[gone]["uuid"]}')
        bench.step = "Apply a build flag to the two selections after one is deleted"
        button(page, re.compile(r"^Mass update")).click()
        shown(page.get_by_text("Available during build", exact=True).filter(visible=True), "the build availability action").click()
        bench.step = "Compare the saved production rows with the bulk selection"
        wait(lambda: variables(bench, route)[keep].get("is_buildtime"), "the surviving selected variable to be updated", 12)
        current = variables(bench, route)
        check(gone not in current, "The bulk update brought back the deleted variable")
        check(not current[untouched]["is_buildtime"], "The bulk update changed an unselected variable")


def production_editor(page, path):
    opened(page, path + "/environment-variables")
    if not page.get_by_label(re.compile(r"^\s*Production\s*$")).filter(visible=True).count():
        button(page, "Developer view").click()
    return field(page, "Production")


def test_PRFP_43(bench, page):
    """Import quoted values and inline comments and keep the values in Developer view after reload."""
    with project_resources(bench) as (_, app):
        route, path = app(dockerfile=True)
        data = ("# fixture comment\n"
                'BENCH_QUOTED="  alpha # beta  "\n'
                "BENCH_HASH=alpha#beta\n"
                "BENCH_COMMENT=alpha # inline note\n")
        expected = {"BENCH_QUOTED": "  alpha # beta  ", "BENCH_HASH": "alpha#beta", "BENCH_COMMENT": "alpha"}
        bench.step = "Import quoted and commented environment variables in Developer view"
        area = production_editor(page, path)
        area.fill(data)
        save(bench, page)
        wait(lambda: expected.keys() <= variables(bench, route).keys(), "the imported variables in the API", 12)
        actual = variables(bench, route)
        check(all(actual[key]["value"] == value for key, value in expected.items()), "The import changed quotes, hashes or comments")
        check(actual["BENCH_COMMENT"].get("comment") == "inline note", "The import lost the inline comment metadata")
        bench.step = "Reload the Developer view and check its exported text"
        text = production_editor(page, path).input_value()
        check(re.search(r"""(?m)^BENCH_QUOTED=(['"])  alpha # beta  \1$""", text),
              "The exported value lost its quotes or whitespace")
        check(re.search(r"(?m)^BENCH_HASH=alpha#beta$", text), "The exported view changed the literal hash value")
        check("fixture comment" not in text, "The exported view treated the standalone comment as data")


def test_PRFP_44(bench, page):
    """Handle repeated Developer view keys consistently without saving duplicate production rows."""
    with project_resources(bench) as (_, app):
        route, path = app(dockerfile=True)
        put_variables(bench, route, ("BENCH_REPEAT",))
        bench.step = "Enter the same variable twice in Developer view"
        area = production_editor(page, path)
        area.fill("BENCH_REPEAT=first\nBENCH_REPEAT=second\nBENCH_SENTINEL=done\n")
        save(bench, page)
        bench.step = "Check that repeated input never creates duplicate production rows"
        page.wait_for_timeout(1100)
        rows = [row for row in bench.api("GET", route + "/envs")
                if row["key"] == "BENCH_REPEAT" and not row.get("is_preview")]
        check(len(rows) == 1, "Repeated text created multiple production rows for the same key")
        actual = variables(bench, route)
        if "BENCH_SENTINEL" in actual:
            check(rows[0]["value"] in ("first", "second"), "The save accepted the text but did not apply a repeated value")
        else:
            check(rows[0]["value"] == "fixture", "A rejected save changed the existing variable")
            shown(page.get_by_text(re.compile("duplicate|already exists", re.I)).filter(visible=True),
                  "a visible reason to reject the repeated key")


@contextmanager
def log_app(bench, *, status_timeout=15, capsys=None):
    with project_resources(bench) as (_, app):
        route, path = app(workload=True)
        uuid = route.split("/")[-1]
        bench.api("POST", route + "/envs", 201,
                  {"key": "TEST_MARKER", "value": name(), "is_runtime": True, "is_buildtime": False})
        queue(bench, uuid)
        started = monotonic()
        ids = wait(lambda: rows if len(rows := containers(uuid)) == 1 else None,
                   "the running runtime log fixture", 35)
        docker_time = monotonic() - started
        state = "unread"

        def running_status():
            nonlocal state
            state = bench.api("GET", route)["status"]
            return state.startswith("running")

        try:
            wait(running_status, "the running status in the API", status_timeout)
        finally:
            if capsys is not None:
                with capsys.disabled():
                    print(f"Docker container after {docker_time:.1f}s, "
                          f"API status {state} after {monotonic() - started:.1f}s from queue response", flush=True)
        yield route, path, ids[0]


def test_PRFP_45(bench, page):
    """Search and download an old marker from more than a thousand runtime log lines."""
    with log_app(bench) as (_, path, container):
        marker = name()
        bench.step = "Write 1050 identifiable log lines inside the container"
        docker("exec", container, "sh", "-ec",
               'for i in $(seq 1 1050); do printf "%s-%04d\\n" "$1" "$i"; done > /proc/1/fd/1',
               "fixture", marker)
        newest, oldest = marker + "-1050", marker + "-0001"
        wait(lambda: newest in docker("logs", "--tail", "10", container, logs=True), "the final Docker log line", 12)
        check(oldest in docker("logs", "--tail", "1050", container, logs=True), "Docker did not retain the first marker")
        bench.step = "Load the full fixture tail and search for its oldest marker"
        opened(page, path + "/logs")
        count = shown(page.locator(".logs-viewer-lines-input"), "the runtime log line count")
        count.fill("1050")
        count.press("Enter")
        search = shown(page.get_by_role("searchbox", name="Find in logs"), "the runtime log search")
        search.fill(oldest)
        shown(page.locator(".log-highlight").filter(has_text=oldest), "the oldest marker after expanding the tail")
        bench.step = "Clear the search and download the displayed log tail"
        search.fill("")
        button(page, "Export").click()
        with page.expect_download(timeout=15000) as pending:
            shown(page.get_by_role("menuitem", name="Download logs", exact=True).filter(visible=True),
                  "the download logs action").click()
        download = pending.value
        try:
            blob = download.path().read_text()
            check(oldest in blob and newest in blob, "The download omitted the first or last Docker log marker")
        finally:
            download.delete()


def test_PRFP_46(bench, page):
    """Display a runtime timestamp in the configured server time zone."""
    with log_app(bench) as (_, path, container):
        server = "servers/" + bench.server
        old = bench.api("GET", server)["settings"]["server_timezone"]
        zone = "Asia/Kathmandu"
        try:
            bench.step = "Set the runner server time zone and write a Docker log marker"
            bench.api("PATCH", server, 201, {"server_timezone": zone})
            marker = name()
            docker("exec", container, "sh", "-ec", 'printf "%s\\n" "$1" > /proc/1/fd/1', "fixture", marker)

            def timestamp():
                return next((line.split(" ", 1)[0] for line in
                             docker("logs", "--timestamps", "--tail", "10", container, logs=True).splitlines()
                             if line.endswith(" " + marker)), None)

            raw = wait(timestamp, "the timestamped Docker log marker", 12)
            instant = datetime.strptime(raw[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            local = instant.astimezone(ZoneInfo(zone))
            month = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")[local.month - 1]
            expected = f"{local.year}-{month}-{local.day:02} {local:%H:%M:%S}"
            bench.step = "Compare the visible log timestamp with the Docker timestamp"
            opened(page, path + "/logs")
            shown(page.get_by_text(marker, exact=True), "the runtime marker")
            row = page.locator("[data-log-line]").filter(has_text=marker)
            stamp = row.locator(".logs-viewer-timestamp").filter(visible=True)
            if not stamp.count():
                button(page, "View").click()
                shown(page.get_by_role("menuitemcheckbox", name="Timestamps", exact=True),
                      "the timestamp toggle").click()
            wait(lambda: stamp.count() and stamp.first.inner_text().strip() == expected,
                 "the timestamp with the configured UTC offset", 12)
        finally:
            bench.api("PATCH", server, 201, {"server_timezone": old})


def test_PRFP_47(bench, page, capsys):
    """Show an unavailable terminal after an application stops and remove its old container from the terminal."""
    with log_app(bench, status_timeout=60, capsys=capsys) as (route, path, _):
        bench.step = "Open the terminal page for the running application"
        opened(page, path + "/terminal")
        check(not page.get_by_text("Terminal unavailable", exact=True).filter(visible=True).count(),
              "The terminal is unavailable while the container is running")
        bench.step = "Stop the application and reopen terminal"
        bench.api("POST", route + "/stop", 200, {})
        uuid = route.split("/")[-1]
        wait(lambda: not containers(uuid), "the stopped application container", 25)
        opened(page, path + "/terminal")
        shown(page.get_by_text("Terminal unavailable", exact=True), "the unavailable terminal state")
        shown(page.get_by_text(re.compile(r"No containers are running")), "the stopped container explanation")
        check(not page.locator(".xterm").filter(visible=True).count(), "A live terminal is still visible for the stopped application")


def test_PRFP_48(bench, page):
    """Handle old configuration, logs and terminal links after an application is deleted."""
    with project_resources(bench) as (_, app):
        route, path = app()
        bench.step = "Verify the application page before deleting the fixture"
        opened(page, path)
        bench.api("DELETE", route)
        bench.api("GET", route, 404)
        for suffix in ("", "/logs", "/terminal"):
            bench.step = f"Follow the deleted application link {suffix or '/configuration'}"
            response = page.goto(path + suffix)
            settle(page)
            missing = page.get_by_text(re.compile(r"^(404|Page not found|Resource not found|Application not found)\.?$", re.I))
            status = response.status if response else None
            check(status in (404, 410) or missing.filter(visible=True).count(),
                  f"The stale application link gave HTTP {status} without a visible not-found state")
            check(not page.locator(".xterm").filter(visible=True).count(), "The stale terminal link opened an active terminal")


def test_PRFP_49(bench, page):
    """Show the latest scheduled task executions and load another page of the selected output."""
    with project_resources(bench) as (_, app):
        route, path = app()
        label = name()
        endpoint = route + "/scheduled-tasks"
        task = bench.api("POST", endpoint, 201,
                         {"name": label, "command": "true", "frequency": "0 1 * * *", "enabled": False})["uuid"]
        owner = row_id("scheduled_tasks", task)
        ids = [name() for _ in range(23)]
        values = []
        for i, uuid in enumerate(ids):
            date = (datetime.now(timezone.utc) - timedelta(minutes=30 - i)).strftime("%Y-%m-%d %H:%M:%S")
            message = "--".join((uuid, "first"))
            if i == len(ids) - 1:
                message += "\n" + "\n".join(f"task-output-{line:03}" for line in range(1, 121))
            values.append(f"({quoted(uuid)},'success',{quoted(message)},{owner},"
                          f"{quoted(date)},{quoted(date)},1)")
        bench.step = "Seed 23 finished executions and one multiline output"
        sql("INSERT INTO scheduled_task_executions "
            "(uuid,status,message,scheduled_task_id,created_at,finished_at,duration) VALUES " + ",".join(values))
        try:
            opened(page, path + "/scheduled-tasks")
            shown(page.get_by_text(label, exact=True), "the scheduled task").click()
            dialog = page.get_by_role("dialog", name="Edit scheduled task", exact=True)
            button(dialog, "Executions").click()
            bench.step = "Open the newest execution and page through its output"
            executions = dialog.get_by_text("Success", exact=True).filter(visible=True)
            wait(lambda: executions.count() >= 20, "the latest execution history", 12)
            check(executions.count() == 20, "The execution list differs from the 20 latest runs")
            executions.first.click()
            shown(dialog.get_by_text("task-output-001", exact=False).filter(visible=True), "the first output page")
            button(dialog, "Load more").click()
            shown(dialog.get_by_text("task-output-120", exact=False).filter(visible=True), "the second output page")
        finally:
            sql("DELETE FROM scheduled_task_executions WHERE scheduled_task_id=" + str(owner))


def test_PRFP_50(bench, page):
    """Identify a multiline variable in Developer view without exporting a truncated value."""
    with project_resources(bench) as (_, app):
        route, path = app(dockerfile=True)
        key = "BENCH_MULTILINE"
        value = "bench-multi-first\nbench-multi-second"
        bench.step = "Create a multiline variable and check its API value"
        bench.api("POST", route + "/envs", 201, {"key": key, "value": value, "is_multiline": True})
        check(variables(bench, route)[key]["value"] == value, "The fixture did not save both lines")
        bench.step = "Read the multiline placeholder in the Developer view export"
        area = production_editor(page, path)
        wait(lambda: key + "=" in area.input_value(), "the multiline key in Developer view", 12)
        export = area.input_value()
        check(re.search(rf"(?mi)^{key}=.*multiline.*normal view", export),
              "Developer view did not identify the multiline variable and point to Normal view")
        check(not any(line in export for line in value.splitlines()),
              "Developer view showed content that it cannot export as an editable value")
