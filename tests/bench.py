import os
import re
import secrets
import subprocess
import time
from urllib.parse import urlsplit

import httpx

from ci.images import PHP_VERSION

BASE = "http://127.0.0.1:8000"
EMAIL = "bench@example.com"


class CheckFailed(AssertionError):
    """Only use messages safe for a public report."""


def check(condition, message):
    if not condition:
        raise CheckFailed(message)


def open_screen(page, path):
    response = page.goto(path)
    check(response is not None, "No page response")
    check(response.status == 200, f"Expected page HTTP 200, got {response.status}")
    actual = urlsplit(page.url).path
    if actual != path:
        # Never include identifiers, query strings or arbitrary redirect targets in the report.
        target = {"/": "dashboard", "/onboarding": "onboarding", "/login": "login",
                  "/projects": "project list"}.get(actual, "another page")
        raise CheckFailed(f"Redirected to {target}")


def wait(probe, expected, timeout=60):
    end = time.monotonic() + timeout
    delay = 0.5
    while True:
        value = probe()
        if value:
            return value
        if time.monotonic() >= end:
            raise CheckFailed(f"Expected {expected} within {timeout}s. Still unavailable")
        time.sleep(delay)
        delay = min(2, delay * 2)


def name():
    return "bench-" + secrets.token_hex(6)


def docker(*args, logs=False):
    return subprocess.check_output(
        ["docker", *args], text=True, timeout=30,
        stderr=subprocess.STDOUT if logs else subprocess.DEVNULL,
    ).strip()


def token(abilities):
    if os.environ["CLUSTER"] == "php":
        # PHP seeds the owner during startup. Never substitute a user if seeding fails.
        grants = {"root": '["read","read:sensitive","write","delete"]', "read": '["read"]',
                  "deploy": '["read","read:sensitive","write","delete","deploy"]'}[abilities]
        if abilities == "root" and "DEP-01" in os.environ["CASES"].split():
            grants = '["read","read:sensitive","write","delete","deploy"]'
        script = (
            r'$user = App\Models\User::findOrFail(0); '
            r'App\Models\InstanceSettings::findOrFail(0)->update(["is_api_enabled" => true]); '
            f'echo $user->createToken("testbench", {grants}, null, 0)->plainTextToken, PHP_EOL;'
        )
        output = docker("exec", "coolify", "php", "artisan", "tinker", "--execute", script)
        match = re.search(r"^\d+\|\S+$", output, re.M)
        check(match, "PHP did not issue an API token for the seeded owner")
        return match[0]
    # The Go root token can already deploy.
    output = docker("exec", "coolify", "coolify", "api:token", name(),
                    "--abilities=" + ("root" if abilities == "deploy" else abilities), "--days=1")
    value = output.splitlines()[-1]
    check(re.fullmatch(r"[0-9]+\|\S+", value), "No API token returned")
    return value


def refused_fields(response, data):
    """Name the refused fields. Only names from our own request are public."""
    try:
        errors = response.json().get("errors") or {}
        names = sorted(key for key in data or {} if key in errors)
    except (AttributeError, TypeError, ValueError):
        return ""
    return f" for {', '.join(names)}" if names else ""


class _Client(httpx.Client):
    def send(self, request, **options):
        """Wait and repeat a request that the rate limit of the Coolify API refused."""
        response = super().send(request, **options)
        delay = response.headers.get("retry-after", "")
        if response.status_code == 429 and response.headers.get("x-ratelimit-remaining") == "0" and delay.isdigit():
            time.sleep(min(int(delay) + 1, 65))
            response = super().send(request, **options)
        return response


class Bench:
    def __init__(self):
        self.step = "Check production startup"
        self.php = os.environ["CLUSTER"] == "php"
        self.http = _Client(base_url=BASE + "/api/v1/", timeout=20, trust_env=False)
        self.server = None

    def start(self):
        def ready():
            logs = docker("logs", "coolify", logs=True)
            for index in (1, 2, 3):
                check(f"Step {index} of 3 failed" not in logs, f"Go startup step {index} failed")
            return all(f"Step {n} of 3 is complete" in logs for n in (1, 2, 3))

        if self.php:
            self.step = "Wait for the PHP production seeder"
            probe = (r'$user = App\Models\User::find(0); '
                     r'if ($user && $user->teams()->where("team_id", 0)->exists()) echo "seeded", PHP_EOL;')
            wait(lambda: "seeded" in docker("exec", "coolify", "php", "artisan", "tinker",
                                           "--execute", probe).splitlines(), "PHP root team membership", 180)
        else:
            wait(ready, "three successful Go startup steps", 180)
        self.step = "Enable API for seeded owner"
        self.http.headers["Authorization"] = "Bearer " + token("root")
        version = self.api("GET", "version")
        check(version, "Empty version response")
        if self.php:
            check(version == PHP_VERSION, f"Expected PHP release {PHP_VERSION}")
        self.team = self.api("GET", "teams/current")["name"]
        check(self.team == "Root Team", "Unexpected seed team")
        if not self.php and os.environ["CLUSTER"] not in ("core", "hunt"):
            self.prepare_server()

    def prepare_server(self):
        if not self.php:
            self.step = "Wait for a Go worker"
            wait(lambda: any(n["state"] == "running" for n in self.api("GET", "workers")["nodes"] or []),
                 "a running worker")
        self.step = "Validate localhost and check the Docker destination"
        server = next(s for s in self.api("GET", "servers") if s["name"] == "localhost")
        self.server = server["uuid"]
        route = "servers/" + self.server
        self.api("POST", route + "/validate", 201, {})

        def usable():
            settings = self.api("GET", route)["settings"]
            return settings["is_usable"] and settings["is_reachable"]

        wait(usable, "a reachable Docker host")
        check(self.api("GET", route + "/destinations"), "Missing Docker destination")

    def api(self, method, path, status=200, data=None, *, bearer=None):
        headers = {} if bearer is None else {"Authorization": "Bearer " + bearer}
        response = self.http.request(method, path, json=data, headers=headers)
        if response.status_code >= 500 and re.search(r"database is locked|SQLITE_BUSY", response.text, re.I):
            raise CheckFailed(f"Database lock during {method} {path.split('/')[0]}")
        if response.status_code != status:
            message = f"{method} {path.split('/')[0]} expected HTTP {status}, got {response.status_code}"
            if response.status_code == 422:
                message += refused_fields(response, data)
            raise CheckFailed(message)
        if path == "version":
            return response.text.strip()
        return response.json() if response.content else None

    def project(self):
        self.step = "Create project"
        return self.api("POST", "projects", 201, {"name": name()})["uuid"]
