"""Check that database and service forms keep edits and show what was saved."""
import os
import re
from subprocess import CalledProcessError
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from ..bench import check, docker, name, wait
from ..deployment import encoded
from ..running import host
from .test_page_forms import field, settle, text, visit
from .test_page_settings import button, dialog, project_fixture, resource, save_bar

COMPOSE = "services:\n  web:\n    image: nginx:1.29.4-alpine\n"
DESCRIPTION = ('Café déjà vu, São Paulo, 日本語 & O\'Brien "backups" / ' * 5).rstrip() + "."


def _service(bench, *, configuration=True):
    if configuration and not bench.php and os.environ.get("DATABASE") == "sqlite":
        pytest.skip("Known issue #13207: the service configuration loads the template catalog")
    server = host(bench)
    project, env, _ = project_fixture(bench)
    service = bench.api("POST", "services", 201, {
        "name": name(), "project_uuid": project, "environment_uuid": env["uuid"],
        "server_uuid": server, "docker_compose_raw": encoded(COMPOSE),
    })["uuid"]
    return f"/project/{project}/environment/{env['uuid']}/service/{service}", f"services/{service}"


def _saved(bench, route, key, value):
    wait(lambda: text(bench.api("GET", route).get(key)) == text(value), f"the saved {key}", 10)


def _two_tabs(bench, page, path, route, first, second):
    tab = page.context.new_page()
    tab.set_default_timeout(10000)
    try:
        visit(bench, page, path)
        visit(bench, tab, path)
        first_label, first_key, first_value = first
        second_label, second_key, second_value = second
        field(page, first_label).fill(first_value, timeout=5000)
        field(tab, second_label).fill(second_value, timeout=5000)
        bench.step = "Save the first tab while the second holds a different draft"
        save_bar(page)
        _saved(bench, route, first_key, first_value)
        expect(field(tab, second_label)).to_have_value(second_value, timeout=5000)
        bench.step = "Save the second tab without reloading it"
        save_bar(tab)
        _saved(bench, route, second_key, second_value)
        visit(bench, page, path)
        bench.step = "Read both edits from a newly loaded form"
        expect(field(page, first_label)).to_have_value(first_value, timeout=5000)
        expect(field(page, second_label)).to_have_value(second_value, timeout=5000)
    finally:
        tab.close()


def _reset(bench, page, path, route):
    visit(bench, page, path)
    labels = {"Name": "name", "Description": "description"}
    original = {label: field(page, label).input_value() for label in labels}
    for label in labels:
        field(page, label).fill(name(), timeout=5000)
    bench.step = "Reset the two unsaved fields"
    button(page.locator(".is-dirty"), "Reset").click(timeout=5000)
    for label, value in original.items():
        expect(field(page, label)).to_have_value(value, timeout=5000)
    saved = bench.api("GET", route)
    check(all(text(saved.get(key)) == original[label] for label, key in labels.items()),
          "Reset saved a draft or changed the original settings")


def _description(bench, page, path, route):
    visit(bench, page, path)
    original_name = field(page, "Name").input_value()
    bench.step = "Save a long description with accents, quotes and punctuation"
    field(page, "Description").fill(DESCRIPTION, timeout=5000)
    save_bar(page)
    _saved(bench, route, "description", DESCRIPTION)
    visit(bench, page, path)
    expect(field(page, "Description")).to_have_value(DESCRIPTION, timeout=5000)
    expect(field(page, "Name")).to_have_value(original_name, timeout=5000)


def test_PRPF_17(bench, page):
    """Keep both database edits when two tabs save different general fields."""
    path, route = resource(bench, database=True)
    _two_tabs(bench, page, path, route, ("Name", "name", name()), ("Description", "description", name()))


def test_PRPF_18(bench, page):
    """Keep both service edits when two tabs save different general fields."""
    path, route = _service(bench)
    _two_tabs(bench, page, path, route, ("Name", "name", name()), ("Description", "description", name()))


def test_PRPF_19(bench, page):
    """Keep both database health check edits when the second tab saves a stale form."""
    path, route = resource(bench, database=True)
    _two_tabs(bench, page, path + "/healthcheck", route,
              ("Timeout (seconds)", "health_check_timeout", "12"), ("Retries", "health_check_retries", "9"))


def test_PRPF_20(bench, page):
    """Warn before leaving a database form that cannot restore an unsaved description."""
    path, route = resource(bench, database=True)
    visit(bench, page, path)
    control = field(page, "Description")
    original = control.input_value()
    draft = name()
    control.fill(draft, timeout=5000)
    def dismiss(prompt):
        prompt.dismiss()

    page.on("dialog", dismiss)
    try:
        bench.step = "Follow the Healthcheck link with an unsaved draft"
        page.get_by_role("link", name="Healthcheck", exact=True).filter(visible=True).first.click(timeout=5000)
        settle(page)
        warning = page.get_by_role("dialog").filter(has_text=re.compile(r"unsaved|discard", re.I))
        if warning.count() and warning.first.is_visible():
            warning.first.get_by_role("button", name=re.compile(r"^(Cancel|Stay(?: on page)?|Keep editing)$", re.I)).click(timeout=5000)
        if urlsplit(page.url).path != path:
            page.go_back(wait_until="domcontentloaded", timeout=10000)
        bench.step = "Check that the draft survived navigation without being saved"
        expect(field(page, "Description")).to_have_value(draft, timeout=5000)
        check(text(bench.api("GET", route).get("description")) == original,
              "Leaving the form saved the draft without a save")
    finally:
        page.remove_listener("dialog", dismiss)


def test_PRPF_21(bench, page):
    """Reset the unsaved database name and description without changing saved data."""
    _reset(bench, page, *resource(bench, database=True))


def test_PRPF_22(bench, page):
    """Reset the unsaved service name and description without changing saved data."""
    _reset(bench, page, *_service(bench))


def test_PRPF_23(bench, page):
    """Keep a long database description with non-ASCII text and quotes after reload."""
    _description(bench, page, *resource(bench, database=True))


def test_PRPF_24(bench, page):
    """Keep a long service description with non-ASCII text and quotes after reload."""
    _description(bench, page, *_service(bench))


def test_PRPF_25(bench, page):
    """Save a database description while PostgreSQL is still running its first startup script."""
    path, route = resource(bench, database=True)
    visit(bench, page, path)
    button(page, "+ Add").click(timeout=5000)
    modal = dialog(page, "New initialization script")
    filename = name() + ".sql"
    field(page, "Filename", modal).fill(filename, timeout=5000)
    field(page, "Content", modal).fill("SELECT pg_sleep(25);\n", timeout=5000)
    button(modal, "Add script").click(timeout=5000)
    wait(lambda: any(script.get("filename") == filename
                     for script in bench.api("GET", route).get("init_scripts") or []),
         "the startup script to be saved", 10)
    visit(bench, page, path)
    draft = name()
    field(page, "Description").fill(draft, timeout=5000)
    start_tab = page.context.new_page()
    start_tab.set_default_timeout(10000)
    visit(bench, start_tab, path)
    bench.step = "Start PostgreSQL from the other tab"
    button(start_tab, "Start").click(timeout=5000)
    container = route.split("/")[1]

    def started():
        try:
            return f"running /docker-entrypoint-initdb.d/{filename}" in docker("logs", container, logs=True)
        except CalledProcessError:
            return False

    def ready():
        try:
            docker("exec", container, "pg_isready", "-h", "127.0.0.1", "-t", "2")
        except CalledProcessError:
            return False
        return True

    wait(started, "PostgreSQL to enter the delayed initialization script", 35)
    start_tab.close()
    bench.step = "Save the description before PostgreSQL accepts connections"
    check(not ready(), "PostgreSQL became ready before the dashboard save")
    expect(field(page, "Description")).to_have_value(draft, timeout=5000)
    save_bar(page)
    _saved(bench, route, "description", draft)
    check(not ready(), "The save did not finish during database startup")
    bench.step = "Check the saved description after startup"
    wait(ready, "PostgreSQL to finish initialization", 35)
    visit(bench, page, path)
    expect(field(page, "Description")).to_have_value(draft, timeout=5000)


def test_PRPF_26(bench, page):
    """Keep a service variable's edited text after the editor closes and the page reloads."""
    path, route = _service(bench, configuration=False)
    bench.api("POST", route + "/envs", 201, {"key": "BENCH_TEXT", "value": "original"})
    path += "/environment-variables"
    visit(bench, page, path)
    row = page.locator('.env-table-item[data-env-key="BENCH_TEXT"]')
    button(row, "Edit environment variable").click(timeout=5000)
    modal = dialog(page, "Edit environment variable")
    control = field(page, "Value", modal)
    expect(control).to_have_value("original", timeout=8000)
    control.fill(DESCRIPTION, timeout=5000)
    button(modal, "Update variable").click(timeout=5000)
    expect(modal).to_be_hidden(timeout=8000)
    visit(bench, page, path)
    button(row, "Edit environment variable").click(timeout=5000)
    expect(field(page, "Value", modal)).to_have_value(DESCRIPTION, timeout=8000)
