"""Check routine team actions with a fresh fixture user and browser session."""
import hashlib
import json
import os
import secrets
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from ..bench import BASE, EMAIL, CheckFailed, check, name, open_screen, wait
from .test_image_reports import quoted, sql
from .test_page_forms import field, save, settle, shown
from .test_page_lists_errors import project_resources

USER_TYPE = r"App\Models\User"


@contextmanager
def fixture_team():
    label = name()
    team = int(sql("INSERT INTO teams (name,show_boarding,created_at,updated_at) "
                   f"VALUES ({quoted(label)},false,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) RETURNING id"))
    try:
        owner = int(sql(f"SELECT id FROM users WHERE email={quoted(EMAIL)}"))
        attach(owner, team, "owner")
        yield team, label
    finally:
        sql(f"DELETE FROM team_invitations WHERE team_id={team}")
        sql(f"DELETE FROM team_user WHERE team_id={team}")
        sql(f"DELETE FROM teams WHERE id={team}")


def attach(user, team, role, grants=None):
    access = "NULL" if grants is None else quoted(json.dumps(grants))
    sql("INSERT INTO team_user (user_id,team_id,role,access,created_at,updated_at) "
        f"VALUES ({user},{team},{quoted(role)},{access},CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)")


@contextmanager
def fixture_user(team, role, grants=None):
    label = name()
    email = label + "@example.invalid"
    # Copy the disposable runner account's password hash inside the database.
    user = int(sql("INSERT INTO users (name,email,password,email_verified_at,current_team_id,created_at,updated_at) "
                   f"SELECT {quoted(label)},{quoted(email)},password,CURRENT_TIMESTAMP,{team},"
                   f"CURRENT_TIMESTAMP,CURRENT_TIMESTAMP FROM users WHERE email={quoted(EMAIL)} RETURNING id"))
    try:
        attach(user, team, role, grants)
        yield user, email
    finally:
        sql(f"DELETE FROM team_invitations WHERE email={quoted(email)}")
        sql(f"DELETE FROM personal_access_tokens WHERE tokenable_type={quoted(USER_TYPE)} AND tokenable_id={user}")
        sql(f"DELETE FROM team_user WHERE user_id={user}")
        sql(f"DELETE FROM users WHERE id={user}")


def fixture_token(user, team, abilities, *, scopes=None):
    secret = secrets.token_hex(32)
    digest = hashlib.sha256(secret.encode()).hexdigest()
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    stored_scopes = "NULL" if scopes is None else quoted(json.dumps(scopes))
    token = int(sql("INSERT INTO personal_access_tokens "
                    "(tokenable_type,tokenable_id,name,token,team_id,abilities,scopes,expires_at,created_at,updated_at) "
                    f"VALUES ({quoted(USER_TYPE)},{user},'Fixture role token',{quoted(digest)},{quoted(str(team))},"
                    f"{quoted(json.dumps(abilities))},{stored_scopes},{quoted(expires)},"
                    "CURRENT_TIMESTAMP,CURRENT_TIMESTAMP) RETURNING id"))
    return f"{token}|{secret}"


def dismiss_release(bench, page):
    dialog = page.locator('dialog[open][aria-labelledby="release-title"]')
    try:
        dialog.wait_for(state="visible", timeout=3000)
    except BrowserTimeout:
        return
    bench.step = "Dismiss the release announcement"
    button = dialog.get_by_role("button", name="Got it", exact=True)
    if bench.php:
        button.click(timeout=3000)
    else:
        url = BASE + "/shell/whats-new/announcement/dismiss"
        with page.expect_response(lambda reply: reply.url == url and reply.request.method == "POST",
                                  timeout=5000) as ack:
            button.click(timeout=3000)
        check(ack.value.ok, f"Release dismissal returned HTTP {ack.value.status}")
    dialog.wait_for(state="hidden", timeout=3000)


@contextmanager
def signed_in(bench, browser, email):
    bench.step = "Sign in with the fixture user in a fresh browser context"
    with closing(browser.new_context(base_url=BASE)) as context:
        page = context.new_page()
        page.set_default_timeout(15000)
        page.add_init_script("""
            localStorage.setItem("popupSponsorship", String(Date.now()));
            localStorage.setItem("popupNotification", String(Date.now()));
            localStorage.setItem("popupRealtime", "disabled");
        """)
        try:
            page.goto("/login")
            if bench.php:
                form = page.locator('form[action="/login"]')
                email_field = form.locator('input[name="email"]')
                password_field = form.locator('input[name="password"]')
                submit = form.locator('button[type="submit"]')
            else:
                email_field = page.get_by_label("Email", exact=True)
                password_field = page.get_by_label("Password", exact=True)
                submit = page.get_by_role("button", name="Login", exact=True)
            email_field.fill(email)
            password_field.fill(os.environ["BENCH_PASSWORD"])
            with page.expect_response(lambda reply: reply.url == BASE + "/login" and reply.request.method == "POST") as login:
                submit.click()
            check(login.value.status in (302, 303), f"Fixture login returned HTTP {login.value.status}")
            page.wait_for_url(lambda url: urlsplit(url).path != "/login", timeout=15000)
        except BrowserError:
            raise CheckFailed("The fixture user could not complete dashboard sign-in") from None
        dismiss_release(bench, page)
        yield page


def edit_description(bench, page, path, value):
    open_screen(page, path)
    settle(page)
    description = field(page, "Description")
    check(description.is_editable(), "The description is disabled for the fixture role")
    description.fill(value)
    save(bench, page)


def choose_team(page, label):
    shown(page.get_by_title("Switch team", exact=True).filter(visible=True), "the team picker").click()
    team_name = page.get_by_text(label, exact=True)
    option = page.locator("button.listbox-option").filter(has=team_name, visible=True)
    shown(option, "the team option with the visible team label").click()
    page.wait_for_url(lambda url: urlsplit(url).path in ("/", "/projects"), timeout=15000)
    settle(page)


def invitation(user_email, team, *, expired=False):
    uuid = secrets.token_hex(16)
    created = datetime.now(timezone.utc) - timedelta(days=30 if expired else 0)
    timestamp = quoted(created.strftime("%Y-%m-%d %H:%M:%S"))
    sql("INSERT INTO team_invitations (uuid,team_id,email,role,link,via,created_at,updated_at) "
        f"VALUES ({quoted(uuid)},{team},{quoted(user_email)},'member','','email',{timestamp},{timestamp})")
    return "/invitations/" + uuid


def open_invitation(page, path):
    try:
        response = page.goto(path)
        return response.status if response else None
    except BrowserError:
        raise CheckFailed("The invitation page did not finish loading") from None


def test_PRFP_51(bench, browser):
    """Save application settings as a member with a project write grant and compare the API."""
    with project_resources(bench) as (environment, app):
        route, path = app()
        project = environment.split("/")[2]
        team = bench.api("GET", "teams/current")["id"]
        scope = {"scope": "project", "uuid": project}
        grants = [dict(scope, levels=["write"])]
        with fixture_user(team, "member", grants) as (user, email), signed_in(bench, browser, email) as page:
            bench.step = "Make the permitted description edit in the signed-in dashboard"
            after = name()
            edit_description(bench, page, path, after)
            wait(lambda: bench.api("GET", route)["description"] == after, "the saved dashboard edit", 20)
            bearer = fixture_token(user, team, ["read", "write"], scopes=[scope])
            bench.step = "Repeat the edit through a token scoped to the same project"
            value = name()
            bench.api("PATCH", route, 200, {"description": value}, bearer=bearer)
            check(bench.api("GET", route, bearer=bearer)["description"] == value,
                  "The scoped API edit did not persist")


def test_PRFP_52(bench, browser):
    """Save team general settings as an administrator."""
    with fixture_team() as (team, _):
        with fixture_user(team, "admin") as (user, email), signed_in(bench, browser, email) as page:
            bearer = fixture_token(user, team, ["read"])
            bench.step = "Edit the team description in the administrator dashboard"
            value = name()
            edit_description(bench, page, "/team", value)
            wait(lambda: bench.api("GET", "teams/current", bearer=bearer).get("description") == value,
                 "the new team description in the administrator API", 20)


def test_PRFP_53(bench, browser):
    """Open application settings and see the saved description as a default team member."""
    with project_resources(bench) as (_, app):
        route, path = app()
        value = name()
        bench.api("PATCH", route, 200, {"description": value})
        team = bench.api("GET", "teams/current")["id"]
        with fixture_user(team, "member") as (user, email), signed_in(bench, browser, email) as page:
            bearer = fixture_token(user, team, ["read"])
            bench.step = "Compare the fixture description in the member API and configuration page"
            check(bench.api("GET", route, bearer=bearer)["description"] == value, "The member API did not return the description")
            open_screen(page, path)
            check(field(page, "Description").input_value() == value, "The member page did not show the saved description")


def test_PRFP_54(bench, browser):
    """Show a default member a readable team settings form with disabled editing controls."""
    with fixture_team() as (team, label):
        with fixture_user(team, "member") as (_, email), signed_in(bench, browser, email) as page:
            bench.step = "Open team settings and inspect the member controls without submitting"
            open_screen(page, "/team")
            settle(page)
            title = field(page, "Name")
            check(title.input_value() == label, "The member did not see the fixture team name")
            check(not title.is_editable() and not field(page, "Description").is_editable(),
                  "Read-only team settings show an editable control")


def test_PRFP_55(bench, browser):
    """Refresh an open team settings page after promotion and save as the new administrator."""
    with fixture_team() as (team, _):
        with fixture_user(team, "member") as (user, email), signed_in(bench, browser, email) as page:
            open_screen(page, "/team")
            check(not field(page, "Description").is_editable(), "The initial member form is not read-only")
            bench.step = "Promote the fixture member while the settings page stays open"
            sql(f"UPDATE team_user SET role='admin' WHERE team_id={team} AND user_id={user}")
            bench.step = "Refresh in the same browser session and use the administrator form"
            value = name()
            edit_description(bench, page, "/team", value)
            wait(lambda: sql(f"SELECT description FROM teams WHERE id={team}") == value,
                 "the edits saved after promotion", 20)


def test_PRFP_56(bench, browser):
    """Keep the dashboard usable after a fixture user's active team membership is removed."""
    with fixture_team() as (active, active_label), fixture_team() as (fallback, fallback_label):
        with fixture_user(active, "member") as (user, email):
            attach(user, fallback, "member")
            with signed_in(bench, browser, email) as page:
                open_screen(page, "/team")
                check(field(page, "Name").input_value() == active_label, "The initial team settings page selected another team")
                bench.step = "Remove the active membership while the page stays open"
                sql(f"DELETE FROM team_user WHERE user_id={user} AND team_id={active}")
                bench.step = "Use the regular dashboard navigation in the same session"
                page.goto("/projects")
                page.locator("main.app-main").wait_for()
                open_screen(page, "/team")
                check(field(page, "Name").input_value() == fallback_label, "The dashboard did not select the remaining team")


def test_PRFP_57(bench, browser):
    """Accept a fixture invitation and show a clear response when the same invitation is used."""
    with fixture_team() as (home, _), fixture_team() as (target, label):
        with fixture_user(home, "member") as (user, email), signed_in(bench, browser, email) as page:
            path = invitation(email, target)
            bench.step = "Accept one invitation using the invited fixture session"
            check(open_invitation(page, path) == 200, "The valid invitation did not show an acceptance page")
            try:
                shown(page.get_by_role("button", name="Accept invitation", exact=True), "the invitation acceptance").click()
                page.wait_for_url("**/team", timeout=15000)
            except BrowserError:
                raise CheckFailed("The invitation did not return to team settings after acceptance") from None
            check(field(page, "Name").input_value() == label, "The team page did not select the team just joined")
            bench.step = "Check the used invitation as the same invited user"
            status = open_invitation(page, path)
            check(status == 404, f"The used invitation returned HTTP {status}, expected HTTP 404")
            check(sql(f"SELECT role FROM team_user WHERE team_id={target} AND user_id={user}") == "member",
                  "The accepted invitation did not leave one member row")


def test_PRFP_58(bench, browser):
    """Show the expired invitation response to the intended fixture recipient."""
    with fixture_team() as (home, _), fixture_team() as (target, _):
        with fixture_user(home, "member") as (_, email), signed_in(bench, browser, email) as page:
            path = invitation(email, target, expired=True)
            bench.step = "Open an expired invitation as the intended fixture user"
            status = open_invitation(page, path)
            check(status == 400, f"The expired invitation returned HTTP {status}, expected HTTP 400")
            check(page.get_by_text("Invitation expired.", exact=False).filter(visible=True).count(),
                  "The expired invitation did not display its reason")


def test_PRFP_59(bench, browser):
    """Switch teams from an application page and reopen the application after switching back."""
    with project_resources(bench) as (_, app), fixture_team() as (other, label):
        _, path = app()
        home = bench.api("GET", "teams/current")
        with fixture_user(home["id"], "member") as (user, email):
            attach(user, other, "member")
            with signed_in(bench, browser, email) as page:
                open_screen(page, path)
                bench.step = "Switch the team from the open application page"
                choose_team(page, label)
                open_screen(page, "/team")
                check(field(page, "Name").input_value() == label, "The switch did not select the new team")
                bench.step = "Switch back before reopening the application's configuration"
                choose_team(page, home["name"])
                open_screen(page, path)
                check(field(page, "Name").is_visible(), "The original application page did not render after switching back")
