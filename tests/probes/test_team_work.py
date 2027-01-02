"""Check invitations for people who receive links from more than one team."""

import json
import os
import re
import subprocess
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from ..bench import BASE, EMAIL, check, name


def _sql(query):
    # Seed the second team and read back invitation rows kept by the real forms.
    if os.environ["DATABASE"] == "sqlite":
        command = ["sudo", "-n", "python3", "-c",
                   "import sqlite3,sys\n"
                   "with sqlite3.connect(sys.argv[1], timeout=3) as db:\n"
                   "    for row in db.execute(sys.argv[2]): print('|'.join(map(str,row)))\n",
                   "/data/coolify/sqlite/coolify.sqlite", query]
    else:
        command = ["docker", "exec", "coolify-db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                   "-U", "coolify", "-d", "coolify", "-c", query]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        check(False, "Actual: the team fixture database did not answer")
    check(result.returncode == 0, "Actual: the team fixture query failed")
    return result.stdout.strip()


class _Page(HTMLParser):
    def __init__(self, response):
        super().__init__()
        self.csrf = None
        self.snapshots = {}
        self.copy_links = {}
        self.script = ""
        self._inertia = False
        self._invitation_id = None
        self.feed(response.text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("name") == "csrf-token":
            self.csrf = attrs.get("content")
        if tag == "input" and attrs.get("name") == "_token" and not self.csrf:
            self.csrf = attrs.get("value")
        if tag == "script" and attrs.get("data-page") == "app":
            self._inertia = True
        key = attrs.get("wire:key", "")
        if key.startswith("team-invitation-") and key.removeprefix("team-invitation-").isdigit():
            self._invitation_id = int(key.removeprefix("team-invitation-"))
        if tag == "button" and attrs.get("aria-label") == "Copy invitation link":
            literal = re.fullmatch(r"copy\(await \('(.*)'\)\)", attrs.get("@click", ""))
            if literal:
                self.copy_links[self._invitation_id] = json.loads('"' + literal[1] + '"')
        snapshot = attrs.get("wire:snapshot")
        if snapshot:
            self.snapshots[json.loads(snapshot)["memo"]["name"]] = snapshot

    def handle_data(self, data):
        if self._inertia:
            self.script += data

    def handle_endtag(self, tag):
        if tag == "script":
            self._inertia = False


def _post(client, path, page, payload, *, livewire=False, form=False):
    check(page.csrf, "Actual: the dashboard form had no CSRF token")
    headers = {"X-CSRF-TOKEN": page.csrf, "Origin": BASE, "Referer": BASE + "/team/members"}
    if livewire:
        headers["X-Livewire"] = ""
    response = client.post(path, headers=headers, **({"data": payload} if form else {"json": payload}))
    check(response.status_code in (200, 204, 302, 303), f"Actual: the dashboard action returned HTTP {response.status_code}")
    return response


def _livewire(client, page, component, method, *, updates=None, args=()):
    snapshot = page.snapshots.get(component)
    check(snapshot, f"Actual: the dashboard did not show the form {component}, only {sorted(page.snapshots)}")
    _post(client, "/livewire/update", page, {"_token": page.csrf, "components": [{
        "snapshot": snapshot, "updates": updates or {},
        "calls": [{"path": "", "method": method, "params": list(args)}],
    }]}, livewire=True)


def _members(client, php):
    params = None if php else {"ui": "svelte"}
    response = client.get("/team/members", params=params)
    if response.is_redirect and urlsplit(response.headers.get("Location", "")).path == "/onboarding":
        page = _Page(client.get("/onboarding", params=params))
        if php:
            _livewire(client, page, "boarding.index", "skipBoarding")
        else:
            _post(client, "/onboarding/skip", page, {})
        response = client.get("/team/members", params=params)
    check(response.status_code == 200, f"Actual: the Members page returned HTTP {response.status_code}")
    return _Page(response)


def _switch(client, php, team):
    page = _members(client, php)
    if php:
        _livewire(client, page, "switch-team", "switch_to", args=(team,))
    else:
        _post(client, "/shell/team", page, {"team_id": team})


def _invitation_id(team, email):
    stored = _sql(f"SELECT id FROM team_invitations WHERE team_id={team} AND email='{email}'")
    check(not stored or stored.isdigit(), "Actual: the team did not have exactly one matching invitation")
    return int(stored) if stored else None


def _pending_link(client, php, invitation_id):
    page = _members(client, php)
    if php:
        link = page.copy_links.get(invitation_id)
    else:
        check(page.script, "Actual: the Members page did not return the invitation list")
        invitations = json.loads(page.script)["props"].get("invitations") or []
        link = next((item["link"] for item in invitations if item["id"] == invitation_id), None)
    check(link and urlsplit(link).path.startswith("/"), "Actual: the pending row did not show a copyable link")
    return link


def _invite(client, php, team, email):
    page = _members(client, php)
    if php:
        _livewire(client, page, "team.invite-link", "viaLink", updates={"email": email, "role": "admin"})
    else:
        _post(client, "/team/members/invitations", page, {"teamId": team, "email": email, "role": "admin", "via": "link"})
    entry = _invitation_id(team, email)
    check(entry, "Actual: the invite form did not save an invitation in the selected team")
    return entry, _pending_link(client, php, entry)


def _guest_view(link):
    parsed = urlsplit(link)
    # Keep the path and its token on the disposable runner regardless of the configured instance URL.
    check(re.fullmatch(r"/auth/link|/invitations/[a-zA-Z0-9-]+", parsed.path),
          "Actual: the copy button did not point to a local invitation route")
    with httpx.Client(base_url=BASE, timeout=5, trust_env=False) as guest:
        response = guest.get(parsed.path + "?" + parsed.query)
    if response.status_code in (302, 303) and urlsplit(response.headers.get("Location", "")).path == "/login":
        return "the invitee was sent to sign in with a password they have not set"
    if response.status_code == 200:
        page = _Page(response)
        if ((page.script and json.loads(page.script).get("component") == "Invitation/Accept")
                or "accept invitation" in response.text.lower()):
            return "the invitation acceptance screen opened"
    return f"the link returned HTTP {response.status_code} without the acceptance screen"


def test_PRPH_07(bench):
    """Keep a second team's invitation usable when the first team revokes its link."""
    team_name = name()
    email = name() + "@example.invalid"
    with httpx.Client(base_url=BASE, timeout=5, trust_env=False) as owner:
        bench.step = "Sign in as the owner and open the first team"
        # The first-run setup is not part of this test.
        _sql("UPDATE teams SET show_boarding=FALSE WHERE id=0 RETURNING id")
        login = _Page(owner.get("/login"))
        _post(owner, "/login", login, {"email": EMAIL, "password": os.environ["BENCH_PASSWORD"],
                                      "_token": login.csrf}, form=True)
        # A user with two teams must choose one at the first sign-in, so add the second team afterwards.
        _members(owner, bench.php)

        bench.step = "Give the seeded owner a second team"
        saved = _sql(f"INSERT INTO teams (name, show_boarding, created_at, updated_at) "
                     f"VALUES ('{team_name}', FALSE, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) RETURNING id")
        check(saved.isdigit(), "Actual: the second team fixture was not created")
        team = int(saved)
        _sql(f"INSERT INTO team_user (team_id, user_id, role) VALUES ({team}, 0, 'owner')")

        bench.step = "Create the first invitation and open it as a new user"
        first_id, first_link = _invite(owner, bench.php, 0, email)
        actual = _guest_view(first_link)
        check(actual == "the invitation acceptance screen opened", f"Expected a usable first invitation. Actual: {actual}.")

        bench.step = "Invite the same person from the second team"
        _switch(owner, bench.php, team)
        second_id, second_link = _invite(owner, bench.php, team, email)

        bench.step = "Revoke only the first team's invitation"
        _switch(owner, bench.php, 0)
        page = _members(owner, bench.php)
        if bench.php:
            _livewire(owner, page, "team.invitations", "deleteInvitation", args=(first_id,))
        else:
            _post(owner, "/team/members/invitations/revoke", page, {"teamId": 0, "invitationId": first_id})
        check(_invitation_id(0, email) is None, "Actual: the first team did not revoke its invitation")
        check(_invitation_id(team, email) == second_id, "Actual: revoking the first invitation changed the second team's pending row")

        bench.step = "Open the remaining pending link as the invitee"
        actual = _guest_view(second_link)
        check(actual == "the invitation acceptance screen opened",
              f"Expected the second team's pending link to open the invitation. Actual: {actual}.")
