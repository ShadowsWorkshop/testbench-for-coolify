"""Keep Save changes available after another control sends a request."""
import re

from ..bench import check, name, wait
from ..deployment import encoded
from ..running import host
from .test_page_action_results import (
    DEAD_HTTP, allow_runner_test_host, edit_description_control, feedback, save_bar_visible, stopped_postgres, visit,
)
from .test_page_forms import field, settle, shown
from .test_page_lists_errors import button, project_resources
from .test_page_team_roles import fixture_team, fixture_token, fixture_user, signed_in


def control(bench, page, label, draft):
    bench.step = f"Edit {label} and check that Save changes appears"
    field(page, label).fill(draft)
    wait(lambda: save_bar_visible(page), "the visible save bar for the first edit", 15)


def choose(page, control_id, option):
    shown(page.locator(f"#{control_id}-trigger"), "the setting selector").click()
    shown(page.get_by_role("option", name=option, exact=True), "the new setting option").click()


def check_draft(bench, page, label, draft, before, saved):
    settle(page)
    page.wait_for_timeout(1100)
    bench.step = f"Compare the {label} draft and the saved API value"
    original = saved() == before
    still_shown = field(page, label).input_value() == draft
    bar_visible = save_bar_visible(page)
    check(original and still_shown and bar_visible,
          f"{label}: API still has the original value: {original}. "
          f"Draft still in the form: {still_shown}. Save changes visible: {bar_visible}.")


def test_PRFP_71(bench, browser):
    """Keep a webhook edit available to save after Send test."""
    with allow_runner_test_host(), fixture_team() as (team, _), fixture_user(team, "admin") as (user, email):
        bearer = fixture_token(user, team, ["read", "read:sensitive", "write"])
        route = "notifications/webhook"
        bench.api("PATCH", route, 200, {"webhook_enabled": True, "webhook_url": DEAD_HTTP}, bearer=bearer)
        key, label = "webhook_authorization_header", "Authorization Header"
        original = bench.api("GET", route, bearer=bearer)[key]
        draft = "Bearer " + name()
        with signed_in(bench, browser, email) as page:
            visit(bench, page, "/notifications/webhook")
            control(bench, page, label, draft)
            bench.step = "Send a test to the runner endpoint without saving the header"
            button(page, "Send test").click()
            outcome = feedback(page, "Test notification sent.", re.compile(r"failed|could not|too many", re.I))
            check(outcome in ("success toast", "error toast"), "The notification test returned no recognized feedback")
            check_draft(bench, page, label, draft, original, lambda: bench.api("GET", route, bearer=bearer)[key])


def test_PRFP_72(bench, page):
    """Keep an edited service description available to save after changing its network setting."""
    with project_resources(bench) as (path, _):
        _, _, project, _, env = path.split("/")
        compose = "services:\n  web:\n    image: nginx:1.29.4-alpine\n"
        uuid = bench.api("POST", "services", 201, {"name": name(), "project_uuid": project,
                         "environment_uuid": env, "server_uuid": bench.server, "instant_deploy": False,
                         "docker_compose_raw": encoded(compose), "connect_to_docker_network": False})["uuid"]
        route = f"services/{uuid}"
        try:
            original = bench.api("GET", route)["description"]
            visit(bench, page, f"{path}/service/{uuid}")
            draft = edit_description_control(bench, page)
            bench.step = "Change the predefined network without saving the description"
            choose(page, "connectToDockerNetwork", "Connect to the predefined Coolify network")
            wait(lambda: bench.api("GET", route)["connect_to_docker_network"], "the saved network choice", 20)
            check_draft(bench, page, "Description", draft, original, lambda: bench.api("GET", route)["description"])
        finally:
            bench.api("DELETE", route)
            bench.api("GET", route, 404)


def test_PRFP_73(bench, page):
    """Keep an edited database description available after the server refuses log forwarding."""
    with stopped_postgres(bench) as (route, path):
        original = bench.api("GET", route)["description"]
        visit(bench, page, path)
        draft = edit_description_control(bench, page)
        bench.step = "Try log forwarding on the fixture server without a log drain"
        choose(page, "isLogDrainEnabled", "Forward logs to the server drain")
        outcome = feedback(page, "Database updated.", re.compile(r"log drain.*not enabled", re.I))
        check(outcome == "error toast", "Log forwarding did not report the missing server drain")
        check_draft(bench, page, "Description", draft, original, lambda: bench.api("GET", route)["description"])


def test_PRFP_74(bench, page):
    """Keep an edited backup frequency available after disabling the schedule."""
    with stopped_postgres(bench) as (route, path):
        backups = route + "/backups"
        schedule = bench.api("POST", backups, 201, {"frequency": "0 0 1 1 *", "enabled": True,
                                                   "backup_now": False, "save_s3": False})["uuid"]

        def row():
            return next(item for item in bench.api("GET", backups) if item["uuid"] == schedule)

        try:
            original = row()["frequency"]
            visit(bench, page, path + "/backups")
            shown(page.get_by_text(original, exact=True).filter(visible=True), "the backup schedule").click()
            draft = "17 4 * * *"
            control(bench, page, "Frequency", draft)
            bench.step = "Disable the schedule without saving the new frequency"
            button(page, "Disable backup").click()
            wait(lambda: not row()["enabled"], "the disabled backup in the API", 20)
            check_draft(bench, page, "Frequency", draft, original, lambda: row()["frequency"])
        finally:
            bench.api("DELETE", f"{backups}/{schedule}")


def test_PRFP_75(bench, page):
    """Keep an edited server description available after refreshing server details."""
    server = host(bench)
    route = f"servers/{server}"
    original = bench.api("GET", route)["description"]
    visit(bench, page, f"/server/{server}")
    draft = edit_description_control(bench, page)
    bench.step = "Refresh the local runner's server details without saving the description"
    button(page, re.compile(r"^(Refresh details|Fetch server details)$")).click()
    outcome = feedback(page, "Server details refreshed.", re.compile(r"could not|failed|unable", re.I))
    check(outcome in ("success toast", "error toast"), "Refreshing server details returned no recognized feedback")
    check_draft(bench, page, "Description", draft, original, lambda: bench.api("GET", route)["description"])
