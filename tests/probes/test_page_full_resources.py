"""Look for page errors in the menus of populated resources."""
import re
from time import monotonic
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError

from ..bench import BASE, check, name, wait
from ..deployment import encoded, queue
from .test_api_contract import _private_key
from .test_notifications import channel
from .test_page_actions import _environment, _page_path
from .test_page_databases import database_form
from .test_page_forms import visit
from .test_page_settings import button, dialog
from .test_pages import GENERAL, TEAM
from .test_running_backups import _executions as backups, _schedule
from .test_running_engines import _ui_settings
from .test_running_parts import _executions as executions, _part, _storage, _task

ORIGIN = urlsplit(BASE).netloc
ACTION = {"logout", "sign-out", "start", "stop", "restart", "redeploy", "delete", "download", "validate"}
ACCOUNT = {p for p in GENERAL + TEAM if p.startswith(
    ("/profile", "/security/", "/team", "/settings", "/notifications", "/shared-variables")
) and not p.endswith("/new")}


def _visit(page, path, deadline):
    errors = set()

    def page_error(error):
        errors.update(re.findall(r"svelte\.dev/e/([a-z_]+)", str(error)) or ["pageerror"])

    page.on("pageerror", page_error)
    try:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return {"time-budget"}, []
        timeout = max(1, min(3000, int(remaining * 1000)))
        response = page.goto(path, wait_until="domcontentloaded", timeout=timeout)
        if response is None or response.status != 200:
            return {f"HTTP-{response.status}" if response else "no-response"} | errors, []
        if urlsplit(page.url).path.rstrip("/") != path.rstrip("/"):
            return {"redirect"} | errors, []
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
            return body.textContent.trim() || node.querySelector('canvas,iframe,input:not([type=hidden])');
        }""", timeout=timeout):
            errors.add("empty-content")
        hrefs = page.locator("nav a[href], aside a[href], a.menu-item[href]").evaluate_all(
            "(links) => links.map(link => link.href)"
        )
        return errors, hrefs
    except BrowserError:
        return errors | {"browser-timeout"}, []
    finally:
        page.remove_listener("pageerror", page_error)


def _walk(bench, page, simple, full, deadline, failures, *, sections=None):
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
            label = suffix.rsplit("/", 1)[-1] or "general"
            bench.step = f"Open {role} {label}"
            errors, hrefs = _visit(page, root + suffix, deadline)
            if errors:
                failures.append(f"{label} {role} {','.join(sorted(errors))}")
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
    uid = bench.api("POST", endpoint, 201, dict(location, name=name()) | fields)["uuid"]
    kind = {"applications": "application", "services": "service", "databases": "database"}[family]
    return _page_path(project, env, kind, uid), f"{family}/{uid}"


def _tag(bench, *routes):
    tag = name()
    bench.api("POST", "tags", 201, {"name": tag})
    for route in routes:
        bench.api("POST", route + "/tags", 201, {"tag_name": tag})


def _volume(bench, route):
    bench.api("POST", route + "/storages", 201,
              {"type": "persistent", "name": name(), "mount_path": "/probe-volume"})


def _job(deadline, probe):
    return wait(probe, "fixture history", max(1, min(15, int(deadline - monotonic() - 33))))


def _deploy(bench, deployment, expected, deadline):
    def terminal():
        state = bench.api("GET", "deployments/" + deployment)["status"]
        return state if state in {"finished", "failed", "cancelled"} else None

    check(_job(deadline, terminal) == expected, "The deployment had the wrong outcome")


def _task_run(bench, task, state, deadline):
    bench.api("POST", task + "/execute", 200, {})
    _job(deadline, lambda: any(row["status"] == state and row.get("finished_at") for row in executions(bench, task)))


def _finish(failures):
    check(not failures, " | ".join(failures))

def test_PRPH_35(bench, page):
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
    deployment = queue(bench, uid)
    task = _task(bench, route, "true")
    failures = []
    try:
        _deploy(bench, deployment, "finished", deadline)
        _task_run(bench, task, "success", deadline)
        bench.api("PATCH", task, 200, {"command": "false"})
        _task_run(bench, task, "failed", deadline)
    except AssertionError:
        failures.append("scheduled-tasks fixture history-unavailable")
    try:
        bench.api("POST", route + "/previews", 201, {"pull_request_id": 35, "docker_tag": "1.29.4-alpine"})
        bench.api("PATCH", route, 200, {"docker_registry_image_name": "localhost:5000/testbench",
                                         "docker_registry_image_tag": "missing-full-resource"})
        try:
            _deploy(bench, queue(bench, uid), "failed", deadline)
        finally:
            bench.api("PATCH", route, 200, {"docker_registry_image_name": "nginx",
                                             "docker_registry_image_tag": "1.29.4-alpine"})
    except AssertionError:
        failures.append("deployments fixture history-unavailable")
    _walk(bench, page, simple, full, deadline, failures)
    _finish(failures)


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
    deadline = monotonic() + 98
    place = _where(bench)
    simple, _ = _create(bench, place, "services", docker_compose_raw=encoded(
        "services:\n  web:\n    image: nginx:1.29.4-alpine\n"))
    full, route = _create(bench, place, "services", docker_compose_raw=encoded(STACK))
    web, worker = (_part(bench, route, part) for part in ("web", "worker"))
    database = _part(bench, route, "store", "databases")
    bench.api("PATCH", web, 200, {"url": f"http://{name()}.example.test/app"})
    bench.api("PATCH", worker, 200, {"exclude_from_status": True})
    _storage(bench, route, web, type="file", mount_path="/probe-note.txt", content="fixture\n")
    task = _task(bench, route, "true", container="web")
    bench.api("POST", route + "/start", 200, {})
    failures = []
    try:
        _job(deadline, lambda: str(bench.api("GET", database).get("status")).startswith("running"))
        schedule = _schedule(bench, database, databases_to_backup="postgres")
        _job(deadline, lambda: any(row.get("status") in {"success", "failed"} for row in backups(bench, schedule)))
        if str(bench.api("GET", worker).get("status")).startswith("running"):
            bench.api("POST", worker + "/stop", 200, {})
            _job(deadline, lambda: str(bench.api("GET", worker).get("status")).startswith("exited"))
    except AssertionError:
        failures.append("backups fixture history-or-stopped-part-unavailable")
    _walk(bench, page, simple, full, deadline, failures)
    _finish(failures)


def _init_script(bench, page, path):
    visit(bench, page, path)
    button(page, "+ Add").click(timeout=4000)
    modal = dialog(page, "New initialization script")
    modal.get_by_label("Filename").fill("fixture.sql", timeout=3000)
    modal.get_by_label("Content").fill("CREATE DATABASE fixture_extra;\n", timeout=3000)
    button(modal, "Add script").click(timeout=4000)
    modal.wait_for(state="hidden", timeout=5000)


def test_PRPH_37(bench, page):
    deadline = monotonic() + 98
    pairs = []
    failures = []
    for engine, port, config in (
        ("postgresql", 18735, {"postgres_conf": encoded("max_connections = 100\n")}),
        ("redis", 18736, {"redis_conf": encoded("maxmemory-policy allkeys-lru\n")}),
    ):
        simple, _ = database_form(bench, engine)
        full, route = database_form(bench, engine)
        pairs.append((simple, full))
        bench.api("PATCH", route, 200, config | {"public_port": port, "is_public": True})
        _ui_settings("postgresqls" if engine == "postgresql" else "redis", route.split("/")[-1], enable_ssl="TRUE")
        _tag(bench, route)
        _volume(bench, route)
        if engine == "postgresql":
            try:
                _init_script(bench, page, full)
                schedule = _schedule(bench, route, databases_to_backup="postgres,fixture_extra,fixture_missing",
                                     dump_all=False)
                _job(deadline, lambda: any(row.get("status") == "failed" for row in backups(bench, schedule)))
            except (AssertionError, BrowserError):
                failures.append("backups fixture failed-execution-unavailable")
    for simple, full in pairs:
        _walk(bench, page, simple, full, deadline, failures)
    _finish(failures)


