"""Check routine team actions for members and administrators."""
import hashlib
import json
import os
import secrets
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from ..bench import BASE, EMAIL, CheckFailed, check, name, open_screen
from .test_image_reports import quoted, sql
from .test_page_forms import field, settle, shown
from .test_status import _app, _location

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


def attach(user, team, role):
    sql("INSERT INTO team_user (user_id,team_id,role,created_at,updated_at) "
        f"VALUES ({user},{team},{quoted(role)},CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)")


@contextmanager
def fixture_user(team, role):
    label = name()
    email = label + "@example.invalid"
    # Copy the disposable runner account's password hash inside the database.
    user = int(sql("INSERT INTO users (name,email,password,email_verified_at,current_team_id,created_at,updated_at) "
                   f"SELECT {quoted(label)},{quoted(email)},password,CURRENT_TIMESTAMP,{team},"
                   f"CURRENT_TIMESTAMP,CURRENT_TIMESTAMP FROM users WHERE email={quoted(EMAIL)} RETURNING id"))
    try:
        attach(user, team, role)
        yield user, email
    finally:
        sql(f"DELETE FROM team_invitations WHERE email={quoted(email)}")
        sql(f"DELETE FROM personal_access_tokens WHERE tokenable_type={quoted(USER_TYPE)} AND tokenable_id={user}")
        sql(f"DELETE FROM team_user WHERE user_id={user}")
        sql(f"DELETE FROM users WHERE id={user}")


def fixture_token(user, team, abilities):
    secret = secrets.token_hex(32)
    digest = hashlib.sha256(secret.encode()).hexdigest()
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
    token = int(sql("INSERT INTO personal_access_tokens "
                    "(tokenable_type,tokenable_id,name,token,team_id,abilities,expires_at,created_at,updated_at) "
                    f"VALUES ({quoted(USER_TYPE)},{user},'Fixture role token',{quoted(digest)},{quoted(str(team))},"
                    f"{quoted(json.dumps(abilities))},{quoted(expires)},"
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


def choose_team(bench, page, label):
    shown(page.get_by_title("Switch team", exact=True).filter(visible=True), "the team picker").click()
    team_name = page.get_by_text(label, exact=True)
    option = page.locator("button.listbox-option").filter(has=team_name, visible=True)
    button = shown(option, "the team option with the visible team label")
    def destination(url):
        return urlsplit(url).path in ("/", "/projects")

    if bench.php:
        # Livewire can redirect back to the same URL. Wait for the new document.
        with page.expect_navigation(url=destination, wait_until="load"):
            button.click()
    else:
        button.click()
        page.wait_for_url(destination, wait_until="load", timeout=15000)
    settle(page)


def generate_invitation(bench, page, email):
    bench.step = "Generate an invitation link from the members page"
    open_screen(page, "/team/members")
    field(page, "Email address").fill(email)

    def is_invitation(reply):
        path = urlsplit(reply.url).path
        if bench.php:
            return reply.request.method == "POST" and "livewire" in path and path.endswith("/update")
        return reply.request.method == "POST" and path == "/team/members/invitations"

    with page.expect_response(is_invitation) as response:
        page.get_by_role("button", name="Generate link", exact=True).click()
    return response.value.status


def invitation_count(team, email):
    return int(sql(f"SELECT COUNT(*) FROM team_invitations WHERE team_id={team} AND email={quoted(email)}"))


def test_PRSX_94(bench):
    """Queue a regular deployment with a deploy-only token."""
    app = _app(bench, _location(bench)).split("/")[-1]
    team = bench.api("GET", "teams/current")["id"]
    with fixture_user(team, "admin") as (user, _):
        bearer = fixture_token(user, team, ["deploy"])
        bench.step = "Request a deployment with the deploy-only token"
        rows = bench.api("POST", "deploy", 200, {"uuid": app}, bearer=bearer).get("deployments") or []
        matching = [row for row in rows if row.get("resource_uuid") == app and row.get("deployment_uuid")]
        check(len(matching) == 1 and len(rows) == 1,
              f"Expected one deployment for the application, got {len(matching)} of {len(rows)} results")
        bench.step = "Read the deployment record with the fixture owner"
        bench.api("GET", "deployments/" + matching[0]["deployment_uuid"])


def test_PRSX_95(bench, browser):
    """Explain why an administrator cannot invite a current member."""
    with fixture_team() as (team, _):
        with fixture_user(team, "member") as (_, member), fixture_user(team, "admin") as (_, admin):
            with signed_in(bench, browser, admin) as page:
                status = generate_invitation(bench, page, member)
                check(status < 500, f"Invitation refusal returned HTTP {status}")
                shown(page.get_by_text("is already a member of", exact=False), "the duplicate member explanation")
                count = invitation_count(team, member)
                check(count == 0, f"Expected no invitation for a current member, got {count}")


def test_PRSX_96(bench, browser):
    """Invite a verified account that belongs to another team."""
    with fixture_team() as (home, _), fixture_team() as (target, _):
        with fixture_user(home, "member") as (user, member), fixture_user(target, "admin") as (_, admin):
            with signed_in(bench, browser, admin) as page:
                status = generate_invitation(bench, page, member)
                check(200 <= status < 300, f"Invitation form returned HTTP {status}")
                shown(page.get_by_text(member, exact=True).filter(visible=True), "the account in pending invitations")
                count = invitation_count(target, member)
                check(count == 1, f"Expected one pending invitation, got {count}")
                accounts = int(sql(f"SELECT COUNT(*) FROM users WHERE email={quoted(member)}"))
                original = int(sql(f"SELECT COUNT(*) FROM users WHERE id={user} AND email={quoted(member)}"))
                check((accounts, original) == (1, 1),
                      f"Expected one account with the original ID, got {accounts} accounts and {original} original IDs")


def test_PRSX_97(bench, browser):
    """Read the team roster as a member in the dashboard and API."""
    with fixture_team() as (team, _), fixture_user(team, "member") as (user, email):
        bearer = fixture_token(user, team, ["read"])
        with signed_in(bench, browser, email) as page:
            bench.step = "Open the member roster"
            open_screen(page, "/team/members")
            shown(page.get_by_text(email, exact=True).filter(visible=True), "the fixture member in the roster")
            count = page.get_by_role("button", name="Generate link", exact=True).filter(visible=True).count()
            check(count == 0, f"Expected no invitation action for a member, saw {count}")
        bench.step = "Read the same roster with a read-only token"
        rows = bench.api("GET", "team/members", bearer=bearer)
        count = sum(int(row["id"]) == user for row in rows)
        check(count == 1, f"Expected one fixture member in the API roster, got {count}")


def test_PRSX_98(bench, browser):
    """Keep the selected team after a fresh login."""
    with fixture_team() as (home, _), fixture_team() as (target, label):
        with fixture_user(home, "member") as (user, email):
            attach(user, target, "member")
            with signed_in(bench, browser, email) as page:
                bench.step = "Select the other team"
                choose_team(bench, page, label)
                open_screen(page, "/team")
                current = field(page, "Name").input_value()
                check(current == label, f"Expected the team {label!r} after switching, got {current!r}")
            with signed_in(bench, browser, email) as page:
                bench.step = "Check the active team on a fresh sign-in"
                open_screen(page, "/team")
                current = field(page, "Name").input_value()
                check(current == label, f"Expected the team {label!r} after login, got {current!r}")


