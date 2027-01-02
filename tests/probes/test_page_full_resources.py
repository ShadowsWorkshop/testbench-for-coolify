"""Look for page errors in the menus of populated resources."""
import os
import re
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Error as BrowserError

from ..bench import BASE, check, name, open_screen, wait
from ..deployment import encoded, queue
from .test_api_contract import _private_key
from .test_notifications import channel
from .test_page_actions import _environment, _page_path
from .test_page_databases import database_form
from .test_page_forms import visit
from .test_pages import GENERAL, TEAM
from .test_running_backups import _executions as backups, _schedule
from .test_running_engines import _command
from .test_running_parts import _executions as executions, _part, _storage, _task

ORIGIN = urlsplit(BASE).netloc
ACTION = {"logout", "sign-out", "start", "stop", "restart", "redeploy", "delete", "download", "validate"}
ACCOUNT = {p for p in GENERAL + TEAM if p.startswith(
    ("/profile", "/security/", "/team", "/settings", "/notifications", "/shared-variables")
) and not p.endswith("/new")}


def button(scope, label):
    return scope.get_by_role("button", name=label, exact=True).filter(visible=True).first


def _field(scope, label):
    pattern = re.compile(rf"^\s*{re.escape(label)}\s*\*?\s*$")
    return scope.get_by_label(pattern).filter(visible=True).first


def _script_error(error):
    text = str(error).splitlines()[0] if str(error) else ""
    match = re.search(r"svelte\.dev/e/([a-z_]+)", text)
    if match:
        return match[1]
    kind = getattr(error, "name", None)
    if kind not in {"TypeError", "ReferenceError", "SyntaxError", "RangeError", "URIError", "EvalError", "Error"}:
        kind = "Error"
    text = re.sub(r"\b[a-z][a-z0-9+.-]*://\S+|\S+@\S+|\b[\w-]+(?:\.[\w-]+)+\b", "[address]", text, flags=re.I)
    text = re.sub(r"\b(?:[\da-f]*:[\da-f:]+|[\w-]*\d[\w-]*|[a-z0-9_-]{20,})\b", "[id]", text, flags=re.I)
    text = re.sub(r"(['\"`])[^'\"`]*\1|/[^\s)]+", "[value]", text)
    return f"{kind} {text[:60]}".strip()


def _go_sqlite(bench):
    return not bench.php and os.environ["DATABASE"] == "sqlite"


def _visit(page, path, deadline, *, php, navigation_ms):
    errors = set()

    def page_error(error):
        # PHP's terminal can raise this exact Alpine error as the page is left.
        if php and getattr(error, "name", None) == "ReferenceError" and str(error).strip() == "selectedContainer is not defined":
            return
        errors.add(_script_error(error))

    page.on("pageerror", page_error)
    try:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return {"time-budget"}, []
        timeout = max(1, min(navigation_ms, int(remaining * 1000)))
        response = page.goto(path, wait_until="domcontentloaded", timeout=timeout)
        if response is None or response.status != 200:
            return {f"HTTP-{response.status}" if response else "no-response"} | errors, []
        if urlsplit(page.url).path.rstrip("/") != path.rstrip("/"):
            went = re.sub(r"[a-z0-9]{20,}", "[id]", urlsplit(page.url).path)
            again = page.goto(path, wait_until="domcontentloaded", timeout=timeout)
            same = urlsplit(page.url).path.rstrip("/") == path.rstrip("/")
            return {f"redirect to {went}, second try {'opens' if same and again and again.status == 200 else 'fails'}"} | errors, []
        try:
            page.wait_for_function("() => document.querySelector('main')?.innerText.trim().length > 0",
                                   timeout=min(timeout, 750))
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
        except BrowserError:
            pass
        main = page.locator("main").first
        if not main.count() or not main.evaluate("""node => {
            const body = node.cloneNode(true);
            body.querySelectorAll('nav,aside,script,style,[hidden]').forEach(el => el.remove());
            return Boolean(body.textContent.trim() || node.querySelector('canvas,iframe,input:not([type=hidden])'));
        }""", timeout=timeout):
            errors.add("empty-content")
        hrefs = page.locator("nav a[href], aside a[href], a.menu-item[href]").evaluate_all(
            "(links) => links.map(link => link.href)"
        )
        editor = page.locator("[data-env-settings-trigger]").filter(visible=True).first
        if path.endswith("/environment-variables") and editor.count() and monotonic() + 2 < deadline:
            editor.click(timeout=1200)
            page.get_by_role("dialog", name="Edit environment variable").first.wait_for(timeout=700)
        return errors, hrefs
    except BrowserError:
        return errors | {"browser-timeout"}, []
    finally:
        page.remove_listener("pageerror", page_error)


def _walk(bench, page, simple, full, deadline, failures, fixtures, *, sections=None):
    """Use the control menu as a fallback if the populated page fails to mount."""
    links = {""} if sections is None else set(sections)
    for role, root in (("control", simple), ("full", full)):
        if root is None:
            continue
        pending = sorted(links)
        seen = set()
        while pending:
            suffix = pending.pop(0)
            if suffix in seen:
                continue
            seen.add(suffix)
            path = root + suffix
            if _go_sqlite(bench) and (path.startswith("/tags/") or re.fullmatch(r"/server/[^/]+/resources", path)):
                continue
            label = suffix.rsplit("/", 1)[-1] or "general"
            if not re.fullmatch(r"[a-z][a-z-]*", label):
                label = "tag" if suffix.startswith("/tags/") else "shared-variables"
            bench.step = f"Open {role} {label}"
            errors, hrefs = _visit(page, path, deadline, php=bench.php,
                                   navigation_ms=9000 if bench.php and suffix == "" else 3000)
            if "browser-timeout" in errors and monotonic() + 1 < deadline:
                retry_errors, retry_hrefs = _visit(page, path, deadline, php=bench.php, navigation_ms=9000)
                if "time-budget" not in retry_errors:
                    errors = (errors - {"browser-timeout"}) | retry_errors
                    hrefs = retry_hrefs or hrefs
            if errors:
                target = fixtures if errors == {"time-budget"} else failures
                target.append(f"{label} {role} {','.join(sorted(errors))}")
            if "time-budget" in errors:
                return
            for href in hrefs:
                url = urlsplit(href)
                if url.netloc != ORIGIN or url.scheme not in {"http", "https"} or url.query:
                    continue
                target = url.path.rstrip("/")
                if sections is None and target.startswith(root + "/"):
                    relative = target[len(root):]
                elif sections is not None and target in sections:
                    relative = target
                else:
                    continue
                if re.fullmatch(r"(?:/[a-z][a-z-]*)+", relative) and not ACTION.intersection(relative.split("/")):
                    links.add(relative)
                    if relative not in seen and relative not in pending:
                        pending.append(relative)
        if sections is None and not links - {""}:
            failures.append(f"general {role} menu-missing")


def _where(bench):
    project, env, server = _environment(bench)
    dest = next(row["uuid"] for row in bench.api("GET", f"servers/{server}/destinations")
                if row["network"] == "coolify")
    return project, env, dict(project_uuid=project, environment_uuid=env, server_uuid=server, destination_uuid=dest)


def _create(bench, place, endpoint, **fields):
    project, env, location = place
    family = endpoint.split("/")[0]
    if family == "applications":
        fields = dict(docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine",
                      autogenerate_domain=False, ports_exposes="80") | fields
    if family == "services":
        fields = {"environment_name": "production"} | fields
    uid = bench.api("POST", endpoint, 201, dict(location, name=name()) | fields)["uuid"]
    kind = {"applications": "application", "services": "service", "databases": "database"}[family]
    return _page_path(project, env, kind, uid), f"{family}/{uid}"


def _tag(bench, *routes):
    tag = name()
    bench.api("POST", "tags", 201, {"name": tag})
    def attach(route):
        bench.api("POST", route + "/tags", 201, {"tag_name": tag})

    if len(routes) == 1:
        attach(routes[0])
    else:
        with ThreadPoolExecutor(max_workers=3) as workers:
            list(workers.map(attach, routes))
    return tag


def _volume(bench, route):
    bench.api("POST", route + "/storages", 201,
              {"type": "persistent", "name": name(), "mount_path": "/probe-volume"})


def _job(deadline, probe, limit=15):
    return wait(probe, "fixture history", max(1, min(limit, int(deadline - monotonic() - 33))))


def _deploy(bench, deployment, expected, deadline):
    def terminal():
        state = bench.api("GET", "deployments/" + deployment)["status"]
        return state if state in {"finished", "failed", "cancelled"} else None

    check(_job(deadline, terminal, 28 if bench.php else 17) == expected, "The deployment had the wrong outcome")


def _task_run(bench, task, state, deadline):
    bench.api("POST", task + "/execute", 200, {})
    _job(deadline, lambda: any(row["status"] == state and row.get("finished_at") for row in executions(bench, task)),
         22 if bench.php else 15)


def _finish(failures, fixtures):
    if failures:
        check(False, "Actual: " + " | ".join(failures) + (" | Control failed. " + " | ".join(fixtures) if fixtures else ""))
    check(not fixtures, "Control failed. " + " | ".join(fixtures))

def test_PRPH_35(bench, page):
    """Open every page of a Docker image application with many settings."""
    deadline = monotonic() + 98
    location = _where(bench)
    simple, _ = _create(bench, location, "applications/dockerimage")
    site = name()
    full, route = _create(bench, location, "applications/dockerimage",
                          domains=f"http://{site}.example.test/web,http://{site}.example.test/status")
    bench.api("PATCH", route, 200, {
        "health_check_enabled": True, "health_check_port": "80", "health_check_path": "/",
        "limits_memory": "128m", "limits_cpus": "1", "custom_labels": encoded("qa.fixture=full"),
        "is_preview_deployments_enabled": True,
    })
    for data in (
        {"key": "PROBE_EMPTY", "value": ""},
        {"key": "PROBE_MULTILINE", "value": "first\nsecond", "is_multiline": True},
        {"key": "PROBE_NOTED", "value": "value", "comment": "Fixture note"},
        {"key": "PROBE_PREVIEW", "value": "preview", "is_preview": True},
    ):
        bench.api("POST", route + "/envs", 201, {"is_runtime": True} | data)
    _volume(bench, route)
    bench.api("POST", route + "/storages", 201,
              {"type": "file", "mount_path": "/probe-note.txt", "content": "file fixture\n"})
    _tag(bench, route)
    uid = route.split("/")[-1]
    failures = []
    fixtures = []
    deployment = queue(bench, uid)
    task = _task(bench, route, "true")
    try:
        _deploy(bench, deployment, "finished", deadline)
        _task_run(bench, task, "success", deadline)
        bench.api("PATCH", task, 200, {"command": "false"})
        _task_run(bench, task, "failed", deadline)
    except AssertionError:
        fixtures.append("scheduled-tasks history-unavailable")
    try:
        bench.api("PATCH", route, 200, {"docker_registry_image_name": "localhost:5000/testbench",
                                         "docker_registry_image_tag": "missing-full-resource"})
        try:
            _deploy(bench, queue(bench, uid), "failed", deadline)
        finally:
            bench.api("PATCH", route, 200, {"docker_registry_image_name": "nginx",
                                             "docker_registry_image_tag": "1.29.4-alpine"})
    except AssertionError:
        fixtures.append("deployments failed-history-unavailable")
    try:
        bench.api("POST", route + "/previews", 201, {"pull_request_id": 35, "docker_tag": "1.29.4-alpine"})
    except AssertionError:
        fixtures.append("previews fixture-unavailable")
    _walk(bench, page, simple, full, deadline, failures, fixtures)
    _finish(failures, fixtures)


STACK = """services:
  web:
    image: nginx:1.29.4-alpine
    environment:
      PROBE_WEB: ${PROBE_SHARED:-one}
  worker:
    image: nginx:1.29.4-alpine
    environment:
      PROBE_WORKER: ${PROBE_SHARED:-one}
  store:
    image: postgres:15.15-alpine
    environment:
      POSTGRES_PASSWORD: fixture-database-only
"""


def test_PRPH_36(bench, page):
    """Open every page of a service with a database, tasks and a backup."""
    if _go_sqlite(bench):
        pytest.skip("#13207: Go/SQLite service pages load the service templates")
    deadline = monotonic() + 98
    place = _where(bench)
    simple, _ = _create(bench, place, "services", docker_compose_raw=encoded(
        "services:\n  web:\n    image: nginx:1.29.4-alpine\n"))
    full, route = _create(bench, place, "services", docker_compose_raw=encoded(STACK))
    web, worker = (_part(bench, route, part) for part in ("web", "worker"))
    database = _part(bench, route, "store", "databases")
    bench.api("PATCH", web, 200, {"url": f"http://{name()}.example.test/app", "exclude_from_status": True})
    _storage(bench, route, web, type="file", mount_path="/probe-note.txt", content="fixture\n")
    _task(bench, route, "true", container="web")
    bench.api("POST", route + "/start", 200, {})
    failures = []
    fixtures = []
    try:
        _job(deadline, lambda: str(bench.api("GET", database).get("status")).startswith("running"))
        if str(bench.api("GET", worker).get("status")).startswith("running"):
            bench.api("POST", worker + "/stop", 200, {})
            _job(deadline, lambda: str(bench.api("GET", worker).get("status")).startswith("exited"))
        _service_backup(bench, page, full)
    except (AssertionError, BrowserError):
        fixtures.append("backups history-or-stopped-part-unavailable")
    _walk(bench, page, simple, full, deadline, failures, fixtures)
    _finish(failures, fixtures)


def _service_backup(bench, page, path):
    visit(bench, page, path + "/storage-backups")
    button(page, "Add backup").click(timeout=3000)
    page.get_by_role("menuitem", name="Database backup", exact=True).click(timeout=3000)
    modal = page.get_by_role("dialog", name="New database backup", exact=True)
    modal.get_by_label("Frequency").fill("0 0 1 1 *", timeout=3000)
    button(modal, "Add schedule").click(timeout=3000)
    modal.wait_for(state="hidden", timeout=4500)
    button(page, "Back up now").filter(visible=True).first.click(timeout=5000)


def _init_script(bench, page, path, route):
    bench.step = "open PostgreSQL General"
    visit(bench, page, path)
    bench.step = "find the + Add button"
    button(page, "+ Add").click(timeout=4000)
    bench.step = "open the New initialization script dialog"
    modal = page.get_by_role("dialog", name="New initialization script", exact=True)
    modal.wait_for(state="visible", timeout=4000)
    filename = name() + ".sql"
    bench.step = "fill the Filename field"
    _field(modal, "Filename").fill(filename, timeout=4000)
    bench.step = "fill the Content field"
    _field(modal, "Content").fill("CREATE DATABASE fixture_extra;\n", timeout=4000)
    bench.step = "submit Add script"
    button(modal, "Add script").click(timeout=4000)
    bench.step = "verify the saved init script in the API"
    wait(lambda: any(row.get("filename") == filename for row in bench.api("GET", route).get("init_scripts") or []),
         "the saved PostgreSQL init script", 8)


def _ssl(bench, page, path, route):
    visit(bench, page, path)
    page.locator("#enableSsl-trigger").click(timeout=3500)
    page.get_by_role("option", name="Enabled", exact=True).click(timeout=3000)
    wait(lambda: bench.api("GET", route).get("enable_ssl") is True, "SSL to be saved", 5)


def test_PRPH_37(bench, page):
    """Open every page of PostgreSQL and Redis with SSL, scripts and backups."""
    deadline = monotonic() + 98
    pairs = []
    failures = []
    fixtures = []
    for engine, port, config in (
        ("postgresql", 18735, {"postgres_conf": encoded("listen_addresses = '*'\nmax_connections = 100\n")}),
        ("redis", 18736, {"redis_conf": encoded("maxmemory-policy allkeys-lru\n")}),
    ):
        simple, _ = database_form(bench, engine)
        full, route = database_form(bench, engine)
        pairs.append((simple, full))
        bench.api("PATCH", route, 200, config | {"public_port": port, "is_public": True})
        try:
            _ssl(bench, page, full, route)
        except (AssertionError, BrowserError):
            fixtures.append("general SSL-unavailable")
        _tag(bench, route)
        _volume(bench, route)
        if engine == "postgresql":
            try:
                _init_script(bench, page, full, route)
            except (AssertionError, BrowserError):
                fixtures.append(f"general init script: could not {bench.step}")
            try:
                _schedule(bench, route, databases_to_backup="postgres,template1", dump_all=False, backup_now=False)
                bench.api("POST", route + "/start", 200, {})
                container = route.split("/")[-1]
                _job(deadline, lambda: bench.api("GET", route)["status"].startswith("running")
                     and _command("exec", container, "pg_isready", "-h", "127.0.0.1"), 24)
                schedule = _schedule(bench, route, databases_to_backup="fixture_missing",
                                     dump_all=False)
                _job(deadline, lambda: any(row.get("status") == "failed" for row in backups(bench, schedule)), 20)
            except (AssertionError, BrowserError):
                fixtures.append("backups failed-execution-unavailable")
    for simple, full in pairs:
        _walk(bench, page, simple, full, deadline, failures, fixtures)
    _finish(failures, fixtures)

def _same_name_tokens(bench, page):
    label = name()
    for _ in range(2):
        visit(bench, page, "/security/api-tokens")
        button(page, "New token").click(timeout=3000)
        form = page.locator("#api-token-create-form")
        form.get_by_label("Description").fill(label, timeout=3000)
        read = form.locator("#permission-read")
        if read.count() and not read.is_checked(timeout=2000):
            read.check(timeout=2000)
        button(page, "Create token").click(timeout=3000)
        form.wait_for(state="hidden", timeout=4500)
    visit(bench, page, "/security/api-tokens")
    check(page.get_by_text(label, exact=True).count() == 2, "The two same-name tokens are missing")


def _invite(bench, page):
    bench.step = "open Team Members"
    open_screen(page, "/team/members")
    email = name() + "@example.invalid"
    bench.step = "choose Admin for the invitation"
    page.locator("#role-trigger").filter(visible=True).first.click(timeout=3500)
    page.get_by_role("option", name="Admin", exact=True).filter(visible=True).first.click(timeout=3500)
    bench.step = "fill the Email address field"
    _field(page, "Email address").fill(email, timeout=3500)
    bench.step = "find the Generate link button"
    generate = button(page, "Generate link")
    generate.wait_for(state="visible", timeout=3500)

    def is_invitation(reply):
        path = urlsplit(reply.url).path
        if reply.request.method != "POST":
            return False
        if bench.php:
            return "livewire" in path and path.endswith("/update") and '"viaLink"' in (reply.request.post_data or "")
        return path == "/team/members/invitations"

    bench.step = "receive the Generate link response"
    with page.expect_response(is_invitation, timeout=6000) as response:
        generate.click(timeout=3000)
    bench.step = "get a successful Generate link response"
    check(response.value.ok, "The invitation action failed")
    bench.step = "find the saved invitation row with a copy link"
    row = page.locator(".data-table-row").filter(has=page.get_by_text(email, exact=True))
    row.get_by_role("button", name="Copy invitation link", exact=True).first.wait_for(timeout=6000)


def test_PRPH_38(bench, page):
    """Open every server, team and account page with equal names and many entries."""
    deadline = monotonic() + 98
    place = _where(bench)
    project, env, location = place
    server = location["server_uuid"]
    failures = []
    fixtures = []
    key = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": _private_key()})["uuid"]
    server_name = name()
    server_fields = {"name": server_name, "private_key_uuid": key, "instant_validate": False, "proxy_type": "none"}
    new_server = bench.api("POST", "servers", 201, server_fields | {"ip": "192.0.2.131"})["uuid"]

    # Account pages share the current login. Measure the baseline before adding account data.
    account_sections = ACCOUNT | {"/servers", "/tags", f"/shared-variables/project/{project}",
                                  f"/shared-variables/environments/project/{project}/environment/{env}",
                                  f"/shared-variables/server/{new_server}"}
    _walk(bench, page, "", None, deadline, failures, fixtures, sections=account_sections)
    same_name = bench.http.post("servers", json=server_fields | {"ip": "192.0.2.132"})
    check(same_name.status_code in {201, 409, 422}, "The second server fixture could not be created")
    for route in ("team/envs", f"projects/{project}/envs", f"projects/{project}/environments/{env}/envs",
                  f"servers/{new_server}/envs"):
        bench.api("POST", route, 201, {"key": "PROBE_" + name().replace("-", "_").upper(),
                                        "value": "fixture value", "comment": "scope fixture"})
    _, app = _create(bench, place, "applications/dockerimage")
    _, database = _create(bench, place, "databases/postgresql")
    _, service = _create(bench, place, "services", docker_compose_raw=encoded(STACK))
    tag = _tag(bench, app, database, service)
    for setup, label in ((_same_name_tokens, "api-tokens"), (_invite, "members")):
        try:
            setup(bench, page)
        except (AssertionError, BrowserError):
            fixtures.append(f"members: could not {bench.step}" if label == "members" else "api-tokens fixture setup-unavailable")
    channels = {
        "webhook": ("webhook_url", "https://example.com/full-resource-fixture"),
        "slack": ("slack_webhook_url", "https://hooks.slack.com/services/T0/B0/full-resource-fixture"),
    }
    originals = {}
    try:
        for kind, (url_field, address) in channels.items():
            try:
                values = bench.api("GET", "notifications/" + kind)
                flags = {key: False for key, value in values.items()
                         if type(value) is bool and key.endswith("_notifications")}
                changes = flags | {kind + "_enabled": True, url_field: address}
                originals[kind] = {key: values.get(key) for key in changes}
                channel(bench, kind, **changes)
            except AssertionError:
                fixtures.append(f"{kind} channel-unavailable")
        _walk(bench, page, None, "", deadline, failures, fixtures, sections=account_sections | {f"/tags/{tag}"})
        _walk(bench, page, f"/server/{server}", f"/server/{new_server}", deadline, failures, fixtures)
    finally:
        for kind, values in originals.items():
            try:
                channel(bench, kind, **values)
            except AssertionError:
                fixtures.append(f"{kind} settings-restore-unavailable")
    _finish(failures, fixtures)



