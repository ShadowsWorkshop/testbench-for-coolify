"""Check which items daily dashboard actions show, copy, or change."""
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

from ..bench import BASE, CheckFailed, check, docker, name, wait
from ..deployment import encoded
from ..running import IMAGE, inspect, running
from .test_running_services import environment
from .test_image_reports import quoted, row_id, sql
from .test_page_action_results import stopped_postgres
from .test_page_forms import save, settle, shown, variables
from .test_page_lists_errors import button, opened, production_editor, project_resources, put_variables


def env_snapshot(bench, route):
    fields = ("key", "value", "comment", "is_preview", "is_literal", "is_multiline",
              "is_shown_once", "is_buildtime", "is_runtime")
    return {row["uuid"]: {field: row.get(field) for field in fields}
            for row in bench.api("GET", route + "/envs")}


def test_PRFP_76(bench, page):
    """Save one Developer view edit and preserve the other rows and their API-visible values."""
    with project_resources(bench) as (_, app):
        route, path = app(dockerfile=True)
        put_variables(bench, route, [f"BENCH_FILLER_{i:02}" for i in range(16)])
        for data in (
            {"key": "BENCH_EDIT", "value": "before", "comment": "keep the note"},
            {"key": "BENCH_EMPTY", "value": ""},
            {"key": "BENCH_QUOTED", "value": "  keep # this  ", "is_literal": True},
            {"key": "BENCH_LINES", "value": "first line\nsecond line", "is_multiline": True},
            {"key": "BENCH_LOCKED", "value": name(), "is_shown_once": True},
        ):
            bench.api("POST", route + "/envs", 201, data)
        original = env_snapshot(bench, route)
        target = variables(bench, route)["BENCH_EDIT"]["uuid"]
        area = production_editor(page, path)
        text = wait(lambda: text if "BENCH_LOCKED=" in (text := area.input_value()) else None,
                    "the saved variables in Developer view", 15)
        edit, count = re.subn(r"(?m)^BENCH_EDIT=before(?=\s*(?:#|$))", "BENCH_EDIT=after", text)
        check(count == 1, "Developer view did not show one editable fixture line")
        bench.step = "Change one production value and keep every other line as shown"
        area.fill("# fixture section\n" + edit)
        save(bench, page)
        wait(lambda: variables(bench, route)["BENCH_EDIT"]["value"] == "after", "the single edited value", 20)
        expected = {**original, target: {**original[target], "value": "after"}}
        actual = env_snapshot(bench, route)
        changed = []
        for uuid, row in (expected | actual).items():
            before, after = expected.get(uuid), actual.get(uuid)
            if before is None:
                fields = ["row added"]
            elif after is None:
                fields = ["row removed"]
            else:
                fields = [field for field in before if before[field] != after[field]]
            if fields:
                scope = "preview" if row["is_preview"] else "production"
                changed.append(f"{row['key']} ({scope}): {', '.join(fields)}")
        check(not changed, "Unexpected changes after the edit. " + ". ".join(sorted(changed)))


def test_PRFP_77(bench, page):
    """Reject two variable names that match after trimming and allow a corrected second save."""
    with project_resources(bench) as (_, app):
        route, path = app(dockerfile=True)
        put_variables(bench, route, ("BENCH_REPEAT", "BENCH_OTHER"))
        original = env_snapshot(bench, route)
        area = production_editor(page, path)
        bench.step = "Add a second line for the same key with spaces before the equals sign"
        area.fill("BENCH_OTHER=changed\nBENCH_REPEAT=first\nBENCH_REPEAT =second\n")
        save(bench, page)
        shown(page.get_by_text(re.compile("Duplicate environment variable key after normalization", re.I))
              .filter(visible=True), "the duplicate name error")
        check(env_snapshot(bench, route) == original, "The refused save changed existing rows")
        bench.step = "Correct the duplicate and save the two valid edits"
        area.fill("BENCH_OTHER=changed\nBENCH_REPEAT=first\n")
        save(bench, page)

        def corrected():
            rows = variables(bench, route)
            return rows.get("BENCH_OTHER", {}).get("value") == "changed" and rows.get("BENCH_REPEAT", {}).get("value") == "first"

        wait(corrected, "both corrected values", 20)


def search_variables(page, key):
    search = shown(page.get_by_placeholder("Search environment variables"), "the variable search")
    search.fill(key)
    rows = page.locator("button[data-env-name-trigger]").filter(visible=True)

    def visible_keys():
        return rows.evaluate_all("(buttons) => buttons.map(button => button.title || button.textContent.trim())")

    try:
        wait(lambda: set(visible_keys()) == {key}, "only matching variable rows", 15)
    except CheckFailed:
        keys = visible_keys()
        raise CheckFailed(f"Search did not show only the matching variable. Visible rows: {len(keys)}. "
                          f"Matching rows: {keys.count(key)}. Search text still in field: {search.input_value() == key}.") from None


def select_production(page, row):
    number = row_id("environment_variables", row["uuid"])
    shown(page.locator(f'[data-env-select-id="{number}"]'), "the production selection checkbox").check()


def test_PRFP_78(bench, page):
    """Update only the current selection after looking up another variable in a long list."""
    with project_resources(bench) as (_, app):
        route, path = app(dockerfile=True)
        keys = [f"BENCH_ROW_{i:02}" for i in range(24)]
        put_variables(bench, route, keys)
        rows = variables(bench, route)
        fixture_ids = {row["uuid"] for row in bench.api("GET", route + "/envs") if row["key"] in keys}
        opened(page, path + "/environment-variables")
        bench.step = "Select a production variable, then search for a different one"
        search_variables(page, keys[0])
        select_production(page, rows[keys[0]])
        search_variables(page, keys[-1])
        check(not page.get_by_text(keys[0], exact=True).filter(visible=True).count(),
              "The search still shows the first selection")
        select_production(page, rows[keys[-1]])
        bench.step = "Change build availability after selecting the new result"
        button(page, re.compile(r"^Mass update")).click()
        shown(page.get_by_text("Available during build", exact=True).filter(visible=True),
              "the build availability action").click()
        wait(lambda: variables(bench, route)[keys[-1]]["is_buildtime"], "the newly selected variable to update", 20)
        changed = {row["uuid"] for row in bench.api("GET", route + "/envs")
                   if row["uuid"] in fixture_ids and row["is_buildtime"]}
        check(changed == {rows[keys[-1]]["uuid"]}, "Build availability changed outside the selected production row")


def test_PRFP_79(bench, page):
    """Keep one application's variable search from hiding rows on a second application."""
    with project_resources(bench) as (_, app):
        first, first_path = app(dockerfile=True)
        second, second_path = app(dockerfile=True)
        put_variables(bench, first, ("BENCH_FIRST_HIT", "BENCH_FIRST_OTHER"))
        put_variables(bench, second, ("BENCH_SECOND_ONE", "BENCH_SECOND_TWO"))
        opened(page, first_path + "/environment-variables")
        bench.step = "Filter the first application's variable list"
        search_variables(page, "BENCH_FIRST_HIT")
        wait(lambda: not page.get_by_text("BENCH_FIRST_OTHER", exact=True).filter(visible=True).count(),
             "the first application's search to finish", 15)
        first_url = urlsplit(page.url)
        bench.step = "Open the second application's variable page in the same browser context"
        opened(page, second_path + "/environment-variables")
        for key in ("BENCH_SECOND_ONE", "BENCH_SECOND_TWO"):
            shown(page.get_by_text(key, exact=True).filter(visible=True), "an unfiltered second application row")
        check(not page.get_by_placeholder("Search environment variables").input_value(),
              "The second application inherited the first application's search")
        if parse_qs(first_url.query).get("env_search") == ["BENCH_FIRST_HIT"]:
            bench.step = "Reopen the first application's saved search address"
            page.goto(first_url.path + "?" + first_url.query)
            settle(page)
            shown(page.get_by_text("BENCH_FIRST_HIT", exact=True).filter(visible=True), "the bookmarked search result")
            check(not page.get_by_text("BENCH_FIRST_OTHER", exact=True).filter(visible=True).count(),
                  "The bookmarked search lost its filter")


def test_PRFP_80(bench, page):
    """Copy the PostgreSQL URL with special characters in its password and check the stored connection string."""
    with stopped_postgres(bench) as (route, path):
        password = "fixture+pass!a%z"
        bench.api("PATCH", route, 200, {"postgres_password": password})
        api_url = bench.api("GET", route)["internal_db_url"]
        page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=BASE)
        try:
            opened(page, path)
            page.evaluate("navigator.clipboard.writeText('')")
            bench.step = "Copy the internal database URL using the dashboard button"
            url_field = shown(page.get_by_label(re.compile(r"URL \(internal\)\s*$")).filter(visible=True),
                              "the internal database URL")
            container = url_field.locator("xpath=..")
            shown(container.get_by_role("button", name="Copy to clipboard", exact=True), "the copy button").click()
            copied = wait(lambda: page.evaluate("navigator.clipboard.readText()"), "the copied URL", 10)
            check(copied == api_url, "The copied internal URL differs from the API")
            try:
                url = urlsplit(copied)
                matches = url.scheme in ("postgres", "postgresql") and url.port == 5432 and unquote(url.password or "") == password
            except ValueError:
                raise CheckFailed("The copied database URL cannot be parsed") from None
            check(matches, "The copied URL changed the password or the port")
        finally:
            page.evaluate("navigator.clipboard.writeText('')")
            page.context.clear_permissions()


def test_PRFP_81(bench, page):
    """Match two task runs across midnight in the local list, execution output, and API."""
    with project_resources(bench) as (_, app):
        route, path = app()
        endpoint = route + "/scheduled-tasks"
        label = name()
        task = bench.api("POST", endpoint, 201, {"name": label, "command": "true", "frequency": "0 1 * * *",
                                                 "enabled": False})["uuid"]
        owner = row_id("scheduled_tasks", task)
        server = "servers/" + bench.server
        old_zone = bench.api("GET", server)["settings"]["server_timezone"]
        zone = "Asia/Kathmandu"
        start = (datetime.now(timezone.utc) - timedelta(days=2)).replace(hour=18, minute=14, second=50, microsecond=0)
        times = [start, start + timedelta(seconds=20)]
        runs = [(name(), name(), instant) for instant in times]
        try:
            bench.api("PATCH", server, 201, {"server_timezone": zone})
            for uuid, marker, instant in runs:
                created = quoted(instant.strftime("%Y-%m-%d %H:%M:%S"))
                sql("INSERT INTO scheduled_task_executions (uuid,status,message,scheduled_task_id,created_at,finished_at,duration) "
                    f"VALUES ({quoted(uuid)},'success',{quoted(marker)},{owner},{created},{created},1)")
            executions = bench.api("GET", f"{endpoint}/{task}/executions")
            bench.step = "Open the task history and compare both local run times with the API"
            opened(page, path + "/scheduled-tasks")
            shown(page.get_by_text(label, exact=True), "the fixture task").click()
            dialog = page.get_by_role("dialog", name="Edit scheduled task", exact=True)
            button(dialog, "Executions").click()
            for uuid, marker, instant in reversed(runs):
                row = next((row for row in executions if row["uuid"] == uuid), None)
                check(row is not None, "The API is missing a fixture run")
                api_date = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
                if api_date.tzinfo is None:
                    api_date = api_date.replace(tzinfo=timezone.utc)
                check(api_date == instant, "The execution API changed the recorded time")
                local = instant.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M:%S")
                shown(dialog.get_by_role("button", name=re.compile(re.escape(local))).filter(visible=True),
                      "the run at its correct local date and time").click()
                shown(dialog.get_by_text(marker, exact=False).filter(visible=True), "the output for the selected run")
        finally:
            sql(f"DELETE FROM scheduled_task_executions WHERE scheduled_task_id={owner}")
            bench.api("PATCH", server, 201, {"server_timezone": old_zone})


def test_PRFP_82(bench, page):
    """Keep the Compose default after saving an edit to a different variable."""
    with project_resources(bench) as (base, _):
        _, _, project, _, env = base.split("/")
        compose = (
            f"services:\n  web:\n    image: {IMAGE}\n"
            '    environment:\n      FIXTURE_RESULT: "${BENCH_FALLBACK-default text}"\n'
            '      FIXTURE_OTHER: "${BENCH_OTHER-initial}"\n'
        )
        uuid = bench.api("POST", "services", 201, {
            "name": name(), "project_uuid": project, "environment_uuid": env, "server_uuid": bench.server,
            "docker_compose_raw": encoded(compose), "instant_deploy": False,
        })["uuid"]
        route, path, part = f"services/{uuid}", f"{base}/service/{uuid}", "web-" + uuid
        try:
            bench.api("PATCH", route + "/envs", 201, {"key": "BENCH_OTHER", "value": "initial"})
            opened(page, path + "/environment-variables")
            bench.step = "Use the Compose default to save the first variable without a value"
            row = page.locator('button[data-env-name-trigger][title="BENCH_FALLBACK"]').filter(visible=True)
            shown(row, "the Compose variable").click()
            button(page, "Use Compose default").click()
            wait(lambda: variables(bench, route)["BENCH_FALLBACK"]["value"] is None,
                 "the unset Compose variable in the API", 15)
            bench.step = "Deploy and check the two values in the first container"
            bench.api("POST", route + "/start", 200, {})
            first = running(bench, part)
            first_env = environment(first)
            check(first_env.get("FIXTURE_RESULT") == "default text", "The first container did not receive the Compose default")
            check(first_env.get("FIXTURE_OTHER") == "initial", "The first container did not receive the other variable")
            bench.step = "Edit only the other variable in Developer view"
            area = production_editor(page, path)
            text = wait(lambda: value if "BENCH_OTHER=" in (value := area.input_value()) else None,
                        "the Compose variables in Developer view", 15)
            changed, count = re.subn(r"(?m)^BENCH_OTHER=initial$", "BENCH_OTHER=edited", text)
            check(count == 1, "The other variable was not available to edit")
            area.fill(changed)
            save(bench, page)
            wait(lambda: variables(bench, route)["BENCH_OTHER"]["value"] == "edited",
                 "the edited variable in the API", 20)
            wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running service status", 90)
            bench.step = "Redeploy and check both values in the replacement container"
            bench.api("POST", route + "/restart", 200, {})
            second = environment(running(bench, part, first["Id"]))
            check(second.get("FIXTURE_OTHER") == "edited", "The replacement container did not receive the edited value")
            check(second.get("FIXTURE_RESULT") == "default text",
                  "Editing the other variable replaced the Compose default with " +
                  ("an empty value." if second.get("FIXTURE_RESULT") == "" else "a different result."))
        finally:
            if inspect(part) is not None and bench.api("GET", route)["status"].startswith("running"):
                bench.api("POST", route + "/stop", 200, {})
                wait(lambda: inspect(part) is None, "the stopped service container to be removed", 90)
            bench.api("DELETE", route)
            bench.api("GET", route, 404)
            wait(lambda: not docker("ps", "-aq", "--filter", f"name={uuid}"), "service cleanup", 30)
