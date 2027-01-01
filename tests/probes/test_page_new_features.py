"""Compare dashboard actions with the API and the runner's Docker host."""
import os
import re
import subprocess
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import CheckFailed, check, docker, name, open_screen, wait
from ..deployment import containers, encoded, queue
from ..running import IMAGE, host, inspect
from .test_new_features import remove, resource
from .test_page_forms import field, settle, shown

WEB = "services:\n  web:\n    image: nginx:1.29.4-alpine\n    working_dir: /tmp\n"


def button(page, title):
    return shown(page.get_by_role("button", name=title, exact=True).filter(visible=True), title)


def menu(page, title):
    return shown(page.get_by_role("menuitem", name=title, exact=True).filter(visible=True), title)


def opened(page, path):
    open_screen(page, path)
    settle(page)


def file_row(page, filename):
    return page.locator(".file-table-grid.data-table-row").filter(has=page.get_by_text(filename, exact=True))


def file_action(page, filename, action):
    row = shown(file_row(page, filename), "the fixture file")
    button(row, "File actions").click()
    shown(row.get_by_text(action, exact=True).filter(visible=True), "the " + action + " action").click()


def in_container(container, *args):
    try:
        docker("exec", container, *args)
        return True
    except subprocess.CalledProcessError:
        return False


@contextmanager
def file_browser(bench, page):
    with resource(bench, "services", docker_compose_raw=encoded(WEB)) as (route, path):
        container = "web-" + route.split("/")[-1]
        bench.step = "Start a service and open the file browser in its working directory"
        bench.api("POST", route + "/start", 200, {})
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "a running service in the API", 35)
        opened(page, path + "/files")
        button(page, "New")
        yield container


def new_file(bench, page, filename):
    if bench.php:
        shown(page.locator('button[x-ref="newTrigger"]'), "the PHP file creation menu trigger").click()
        action = page.locator("button.listbox-option").filter(has_text="New file").filter(visible=True)
        shown(action, "the New file menu item").click()
    else:
        button(page, "New").click()
        menu(page, "New file").click()
    dialog = page.get_by_role("dialog", name="New file", exact=True)
    field(page, "File name", dialog).fill(filename)
    button(dialog, "Create file").click()


def test_PRFP_01(bench, page):
    """Create, rename and delete a file in the dashboard and check each change in Docker."""
    with file_browser(bench, page) as container:
        first, second = name() + ".txt", name() + " report.txt"
        bench.step = "Create a file through the dashboard"
        new_file(bench, page, first)
        shown(file_row(page, first), "the new file row")
        check(in_container(container, "test", "-f", "/tmp/" + first), "Docker did not show the new file")
        bench.step = "Rename the file to a name containing a space"
        file_action(page, first, "Rename")
        field(page, "New name").fill(second)
        button(page, "Rename").click()
        shown(file_row(page, second), "the renamed file row")
        check(in_container(container, "test", "-f", "/tmp/" + second)
              and in_container(container, "test", "!", "-e", "/tmp/" + first),
              "Docker did not show the renamed file")
        bench.step = "Reject a file name containing a slash"
        new_file(bench, page, "missing-folder/invalid.txt")
        shown(page.get_by_text("Invalid file name.").filter(visible=True), "the invalid name message")
        check(in_container(container, "test", "!", "-e", "/tmp/missing-folder"),
              "The invalid name created a directory")
        bench.step = "Delete the renamed file through the dashboard"
        file_action(page, second, "Delete")
        button(page, "Delete").click()
        wait(lambda: file_row(page, second).count() == 0 and
             in_container(container, "test", "!", "-e", "/tmp/" + second), "file removal in the dashboard and Docker", 12)


def test_PRFP_02(bench, page):
    """Download the current binary bytes after a file with spaces in its name is updated."""
    with file_browser(bench, page) as container:
        filename = name() + " bytes.bin"
        for version, expected in enumerate((b"first\x00\xff\n", b"second\x00\xfe\n"), start=1):
            bench.step = f"Write and download binary fixture version {version}"
            docker("exec", container, "sh", "-ec", 'printf "%b" "$2" > "/tmp/$1"',
                   "fixture", filename, "".join(f"\\0{byte:03o}" for byte in expected))
            button(page, "Refresh").click()
            shown(file_row(page, filename), "the binary file row")
            with page.expect_download(timeout=18000) as pending:
                file_action(page, filename, "Download")
            download = pending.value
            try:
                check(download.suggested_filename == filename, "The file download changed the file name")
                check(download.path().read_bytes() == expected, "The download bytes differ from the file in Docker")
            finally:
                download.delete()
        bench.step = "Remove the binary file and check the refreshed dashboard"
        docker("exec", container, "rm", "/tmp/" + filename)
        button(page, "Refresh").click()
        wait(lambda: file_row(page, filename).count() == 0, "the removed file to disappear", 10)


def app_settings(**fields):
    return dict(docker_registry_image_name="localhost:5000/testbench", docker_registry_image_tag="1",
                ports_exposes="8080", autogenerate_domain=False, **fields)


def test_PRFP_03(bench, page):
    """Keep a starred application linked after a name change and remove its shortcut."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        bench.step = "Star the application and find its shortcut on the dashboard"
        opened(page, path)
        button(page, "Star").click()
        button(page, "Unstar")
        opened(page, "/")
        first = bench.api("GET", route)["name"]
        shown(page.get_by_role("link", name="Open " + first, exact=True), "the starred application shortcut")
        bench.step = "Rename the application in the API and load the dashboard again"
        second = name()
        bench.api("PATCH", route, 200, {"name": second})
        opened(page, "/")
        shortcut = shown(page.get_by_role("link", name="Open " + second, exact=True), "the renamed starred application")
        check((shortcut.get_attribute("href") or "").endswith(path), "The shortcut has the wrong application URL")
        bench.step = "Remove the star and verify the shortcut stays removed after reload"
        button(page, "Unstar " + second).click()
        wait(lambda: not shortcut.count(), "the shortcut to disappear", 12)
        opened(page, "/")
        check(not shortcut.count(), "The shortcut returned after reload")


def test_PRFP_04(bench, page):
    """Search the team deployment list and open the same deployment found by the API."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        app = route.split("/")[-1]
        bench.step = "Create a deployment for a team application"
        bench.api("POST", route + "/envs", 201, {"key": "TEST_MARKER", "value": name(),
                                                "is_runtime": True, "is_buildtime": False})
        deployment = queue(bench, app)
        row = bench.api("GET", f"deployments/{deployment}")
        check(row["deployment_uuid"] == deployment, "The API returned a different deployment")
        application = bench.api("GET", route)["name"]
        bench.step = "Find the deployment in the unfiltered team list"
        opened(page, "/deployments")
        search = shown(page.get_by_role("searchbox", name="Search deployments"), "the team deployments search")
        link = page.locator("a.dashboard-deployment-table-grid").filter(
            has=page.get_by_text(application, exact=True))
        shown(link, "the application deployment before applying a search")
        expected = path + "/deployment/" + deployment
        check(urlsplit(link.first.get_attribute("href") or "").path == expected,
              "The unfiltered deployment row links to a different detail path")
        bench.step = "Search the team list for a name with no deployment"
        search.fill(name())
        shown(page.get_by_text("No deployments found", exact=True), "the empty search result")
        bench.step = "Search the team list for the known application"
        search.fill(application)
        shown(link, "the application deployment after searching for its exact name")
        check(urlsplit(link.first.get_attribute("href") or "").path == expected,
              "The filtered deployment row links to a different detail path")
        bench.step = "Clear the team deployment search and open the detail page"
        search.fill("")
        shown(link, "the deployment after clearing the filter").click()
        page.wait_for_url("**" + expected, timeout=12000)
        wait(lambda: bench.api("GET", f"deployments/{deployment}")["status"] not in
             ("queued", "pending", "in_progress"), "the fixture deployment to finish before cleanup", 30)


def test_PRFP_05(bench, page):
    """Download raw runtime logs and compare a fixture line with Docker."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        app = route.split("/")[-1]
        bench.api("POST", route + "/envs", 201, {"key": "TEST_MARKER", "value": name(),
                                                "is_runtime": True, "is_buildtime": False})
        queue(bench, app)
        def running():
            ids = containers(app)
            return inspect(ids[0]) if len(ids) == 1 else None

        row = wait(running, "the running log fixture container", 35)
        marker = name()
        bench.step = "Write a line to Docker and open the runtime logs"
        docker("exec", row["Id"], "sh", "-ec", 'printf "%s\\n" "$1" > /proc/1/fd/1', "fixture", marker)
        wait(lambda: marker in docker("logs", "--tail", "10", row["Id"], logs=True), "the Docker log marker", 12)
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the application status in the API", 12)
        opened(page, path + "/logs")
        shown(page.get_by_text(marker, exact=True), "the Docker log marker in the dashboard")
        bench.step = "Turn off log filtering and download the raw output"
        button(page, "Export").click()
        toggle = shown(page.get_by_role("menuitemcheckbox", name="Hide secrets"), "the export option")
        check(toggle.get_attribute("aria-checked") == "true", "Log filtering was not on when the menu opened")
        toggle.click()
        check(toggle.get_attribute("aria-checked") == "false", "The raw export option did not take effect")
        with page.expect_download(timeout=15000) as pending:
            menu(page, "Download logs").click()
        download = pending.value
        try:
            check(marker in download.path().read_text(), "The raw download missed the verified Docker log line")
        finally:
            download.delete()


def test_PRFP_06(bench, page):
    """Mount an existing volume by name and retain its data when the application is removed."""
    volume = name()
    marker = name()
    docker("volume", "create", volume)
    try:
        docker("run", "--rm", "-v", f"{volume}:/fixture", IMAGE, "sh", "-ec",
               'printf "%s" "$1" > /fixture/marker', "fixture", marker)
        with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
            bench.step = "Attach the existing Docker volume from the application dashboard"
            opened(page, path + "/persistent-storage")
            button(page, "Add mount").click()
            menu(page, "Volume mount").click()
            shown(page.locator("#existing_volume-trigger"), "the existing volume selector").click()
            shown(page.get_by_role("option", name=volume, exact=True), "the fixture Docker volume").click()
            dialog = page.get_by_role("dialog", name="Add volume mount")
            field(page, "Destination Path", dialog).fill("/fixture")
            button(dialog, "Add volume").click()
            bench.step = "Check that the application API lists the added external mount"
            def saved_mount():
                rows = bench.api("GET", route + "/storages")["persistent_storages"]
                return next((row for row in rows if row.get("name") == volume
                             and row.get("mount_path") == "/fixture" and row.get("is_external")), None)

            storage = wait(saved_mount, "the saved external mount in the API", 12)
            bench.step = "Check that the Add volume mount dialog closed after saving"
            try:
                dialog.wait_for(state="hidden", timeout=3500)
                stuck_dialog = False
            except BrowserTimeout:
                stuck_dialog = True
                page.keyboard.press("Escape")
                dialog.wait_for(state="hidden", timeout=3500)
            bench.step = "Change the destination of the saved mount"
            destination = page.locator(f'input[name="forms.{storage["id"]}.mountPath"]').filter(visible=True)
            shown(destination, "the volume destination").fill("/moved")
            save = page.locator(".is-dirty button").filter(has_text="Save changes").filter(visible=True)
            shown(save, "the save button for the edited mount").click()

            def mount_path():
                rows = bench.api("GET", route + "/storages")["persistent_storages"]
                return next((row["mount_path"] for row in rows if row["name"] == volume), None)

            wait(lambda: mount_path() == "/moved", "the edited mount in the API", 12)
            bench.step = "Reject a relative destination in the API"
            bench.api("PATCH", route + "/storages", 422,
                      {"uuid": storage["uuid"], "type": "persistent", "mount_path": "relative"})
            check(mount_path() == "/moved", "The invalid edit changed the mount")
            bench.step = "Deploy and read the original data at the new destination"
            app = route.split("/")[-1]
            bench.api("POST", route + "/envs", 201, {"key": "TEST_MARKER", "value": name(),
                                                    "is_runtime": True, "is_buildtime": False})
            queue(bench, app)

            def mounted():
                ids = containers(app)
                return ids[0] if len(ids) == 1 and in_container(ids[0], "test", "-f", "/moved/marker") else None

            container = wait(mounted, "the existing data in the application", 30)
            check(docker("exec", container, "cat", "/moved/marker") == marker,
                  "The mounted volume does not contain the original data")
        bench.step = "Verify application deletion preserved the external volume"
        docker("volume", "inspect", volume)
        check(docker("run", "--rm", "-v", f"{volume}:/fixture:ro", IMAGE, "cat", "/fixture/marker") == marker,
              "Deleting the application changed the existing Docker volume")
        bench.step = "Compare the saved mount with the Add volume mount dialog state"
        check(not stuck_dialog, "The mount saved in the API, but the Add volume mount dialog stayed open")
    finally:
        docker("volume", "rm", volume)

def create_dashboard_token(bench, page, tag):
    bench.step = "Open the New API token dialog"
    opened(page, "/security/api-tokens")
    button(page, "New token").click()
    form = page.get_by_role("dialog", name="New API token", exact=True)
    bench.step = "Fill the token description and keep the default expiry"
    shown(form.get_by_placeholder("CI deployment token"), "the token description field").fill(tag)
    shown(form.get_by_text("30 days", exact=True).filter(visible=True), "the default 30-day expiry")
    bench.step = "Submit the token form"
    button(form, "Create token").click()
    issued = page.get_by_role("dialog", name="Copy your token", exact=True)
    bench.step = "Read the issued token and close its dialog"
    secret = shown(issued.get_by_role("textbox"), "the issued token field").input_value()
    button(issued, "Done").click()
    return secret


def token_action(page, tag, action):
    button(page, "Actions for " + tag).click()
    menu(page, action).click()


def confirm_token_action(page, title, action, tag):
    dialog = shown(page.get_by_role("dialog", name=title, exact=True), title)
    confirmation = dialog.get_by_label("Token description", exact=True).filter(visible=True)
    if confirmation.count():
        confirmation.fill(tag)
    button(dialog, action).click()


def revoke_dashboard_token(bench, page, tag):
    bench.step = "Find the token and open the revoke dialog"
    opened(page, "/security/api-tokens")
    field(page, "Search tokens").fill(tag)
    shown(page.get_by_text(tag, exact=True), "the test token before revocation")
    token_action(page, tag, "Revoke")
    bench.step = "Confirm token revocation and check that the token disappears"
    confirm_token_action(page, "Confirm API Token Revocation?", "Revoke token", tag)
    wait(lambda: not page.get_by_text(tag, exact=True).filter(visible=True).count(),
         "the revoked token to disappear from the list", 12)


def token_status(bench, secret):
    return bench.http.get("projects", headers={"Authorization": "Bearer " + secret}).status_code


def test_PRFP_07(bench, page):
    """Pause, resume and revoke a dashboard token and check API access after each action."""
    tag = name()
    secret = create_dashboard_token(bench, page, tag)
    try:
        shown(page.get_by_text(tag, exact=True), "the new token in the table")
        check(token_status(bench, secret) == 200, "The new token cannot read projects")
        bench.step = "Pause the token and check that the API refuses it"
        token_action(page, tag, "Pause")
        wait(lambda: token_status(bench, secret) in (401, 403), "the paused token to be refused", 12)
        bench.step = "Resume the token and check that API access returns"
        token_action(page, tag, "Resume")
        wait(lambda: token_status(bench, secret) == 200, "the resumed token to work", 12)
    finally:
        revoke_dashboard_token(bench, page, tag)
        wait(lambda: token_status(bench, secret) in (401, 403), "the revoked token to be refused", 12)


def test_PRFP_08(bench, page):
    """Persist the keyboard order of two starred application pages and remove both shortcuts."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        first, second = "Advanced", "Environment Variables"
        bench.step = "Star two configuration pages for an application listed by the API"
        bench.api("GET", route)
        opened(page, path)
        starred = page.get_by_role("list", name="Starred pages", exact=True).filter(visible=True).first

        def shortcut(title):
            return starred.get_by_role("link", name=title, exact=True)

        def ordered(before, after):
            one, two = shortcut(before).bounding_box(), shortcut(after).bounding_box()
            return one and two and one["y"] < two["y"]

        def toggle(title):
            return page.locator('button.starred-menu-toggle').filter(visible=True).and_(
                page.get_by_role("button", name="Star " + title, exact=True))

        try:
            for title in (first, second):
                shown(toggle(title), "the configuration page star").click()
                shown(shortcut(title), "the starred page shortcut")
            check(ordered(first, second), "The two page shortcuts are not in the order they were starred")
            bench.step = "Move the second shortcut up and reload the page"
            with page.expect_response(lambda reply: reply.url.endswith("/profile/starred-menu-items")
                                      and reply.request.method == "PUT", timeout=12000) as pending:
                shortcut(second).press("Alt+ArrowUp")
            check(pending.value.ok, "The save request for the starred pages failed")
            check(ordered(second, first), "The keyboard move did not change the visual order")
            opened(page, path)
            shown(shortcut(first), "the first shortcut after reload")
            shown(shortcut(second), "the second shortcut after reload")
            check(ordered(second, first), "The new shortcut order was lost after reload")
        finally:
            bench.step = "Remove both test shortcuts"
            for title in (first, second):
                if starred.count() and shortcut(title).count():
                    with page.expect_response(lambda reply: reply.url.endswith("/profile/starred-menu-items")
                                              and reply.request.method == "PUT", timeout=12000):
                        button(starred, "Star " + title).click()


def test_PRFP_09(bench, page):
    """Search the Usage dashboard and open the server listed in the API."""
    uuid = host(bench)
    server = bench.api("GET", "servers/" + uuid)
    bench.step = "Find the API server on the Usage dashboard"
    opened(page, "/dashboard/usage")
    search = shown(page.get_by_placeholder("Search by name or IP"), "the server usage search")
    row = page.locator(".usage-fleet-grid.data-table-row").filter(
        has=page.get_by_role("link", name=server["name"], exact=True))
    shown(row, "the runner server usage row")
    bench.step = "Search for a missing server, then find the runner server again"
    search.fill(name())
    shown(page.get_by_text("No matching servers", exact=True), "the empty server search result")
    search.fill(server["name"])
    shown(row, "the runner server usage row after filtering")
    bench.step = "Open the server from the usage result"
    link = row.get_by_role("link", name=server["name"], exact=True)
    check(f"/server/{uuid}" in (link.get_attribute("href") or ""), "The usage row links to a different server")
    check(bench.api("GET", f"servers/{uuid}/metrics?types=cpu&minutes=5").keys() == {"cpu"},
          "The same server did not return CPU metrics in the API")
    link.click()
    page.wait_for_url("**/server/" + uuid, timeout=12000)


def test_PRFP_10(bench, page):
    """Keep the selected UI scale across navigation and safely fall back from an invalid stored value."""
    bench.step = "Change the desktop UI scale under Appearance"
    path = "/profile/appearance"
    opened(page, path)
    baseline = page.evaluate("localStorage.getItem('uiScale')")
    root = page.locator("html")
    try:
        shown(page.locator("button").filter(has_text="80%").filter(visible=True), "the 80 percent option").click()
        wait(lambda: root.get_attribute("data-ui-scale") == "80", "the requested UI scale", 10)
        opened(page, "/projects")
        check(root.get_attribute("data-ui-scale") == "80", "The desktop scale was lost on another page")
        bench.step = "Check that an invalid saved scale falls back to 100 percent"
        page.evaluate("localStorage.setItem('uiScale', 'invalid')")
        opened(page, path)
        check(root.get_attribute("data-ui-scale") == "100", "An invalid stored UI scale did not use the default")
    finally:
        page.evaluate("""value => {
            if (value === null) localStorage.removeItem('uiScale')
            else localStorage.setItem('uiScale', value)
        }""", baseline)


def test_PRFP_11(bench, page):
    """Show when a database has no backup or only a disabled schedule on the team dashboard."""
    with resource(bench, "databases/postgresql", image="postgres:15.15-alpine") as (route, _):
        database = bench.api("GET", route)["name"]
        schedules = route + "/backups"

        def coverage(label):
            opened(page, "/dashboard/backups")
            search = shown(page.get_by_placeholder("Search by name", exact=True), "the team backup search")
            search.fill(database)
            row = page.locator(".backups-fleet-grid.data-table-row").filter(has_text=database)
            shown(row.get_by_text(label, exact=True), "the " + label + " backup status")
            return search

        bench.step = "Find the database with no backup schedule"
        coverage("No backup")
        bench.step = "Add a disabled database schedule and compare with the dashboard"
        data = {"frequency": "0 1 * * *", "enabled": False}
        uuid = bench.api("POST", schedules, 201, data)["uuid"]
        schedule = f"{schedules}/{uuid}"
        try:
            search = coverage("Disabled")
            search.fill(name())
            shown(page.get_by_text("No matching backups", exact=True), "the empty backup search result")
        finally:
            bench.api("DELETE", schedule)
        bench.step = "Check that the dashboard shows no backup after schedule removal"
        check(not any(item["uuid"] == uuid for item in bench.api("GET", schedules)),
              "The deleted backup schedule still appears in the API")
        coverage("No backup")


def save_file_mount(bench, page, mount, fields, submit, destination):
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        bench.step = "Open the storage mount dialog and enter the fixture paths"
        opened(page, path + "/persistent-storage")
        button(page, "Add mount").click()
        menu(page, mount).click()
        dialog = page.get_by_role("dialog", name="Add " + mount.lower(), exact=True)
        for label, value in fields.items():
            field(page, label, dialog).fill(value)
        button(dialog, submit).click()
        storages = route + "/storages"

        def find_mount():
            rows = bench.api("GET", storages)["file_storages"]
            return next((row for row in rows if row["mount_path"] == destination), None)

        bench.step = "Verify the dashboard saved a storage record through the API"
        saved = wait(find_mount, "the saved file or directory mount", 12)
        bench.step = "Verify the saved mount closes its dialog"
        try:
            dialog.wait_for(state="hidden", timeout=3500)
        except BrowserTimeout:
            raise CheckFailed("The mount saved in the API, but the mount dialog stayed open") from None
        check(bool(saved["is_directory"]) == (mount == "Directory mount"), "The API returned the wrong mount type")
        if mount == "Host file mount":
            check(saved.get("is_host_file"), "The API did not mark the source as an existing host file")
        bench.step = "Edit the mount destination and verify it after reloading the storage list"
        edited = destination + "-edited"
        data = {"uuid": saved["uuid"], "type": "file", "mount_path": edited}
        bench.api("PATCH", storages, 200, data)
        opened(page, path + "/persistent-storage")
        tabs = page.get_by_role("button", name=re.compile(r"^" + ("Directories" if mount == "Directory mount" else "Files")))
        if tabs.count():
            tabs.first.click()
        shown(page.get_by_text(edited, exact=True).filter(visible=True), "the edited destination in the storage list")
        bench.step = "Delete the mount and verify removal through the API"
        bench.api("DELETE", storages + "/" + saved["uuid"])
        check(not any(item["uuid"] == saved["uuid"] for item in bench.api("GET", storages)["file_storages"]),
              "The deleted mount still appears in the API")
        bench.step = "Reject an empty destination in the same mount dialog"
        button(page, "Add mount").click()
        menu(page, mount).click()
        label = "Destination Directory" if mount == "Directory mount" else "Destination Path"
        destination_field = field(page, label, dialog)
        destination_field.fill("")
        button(dialog, submit).click()
        check(destination_field.evaluate("(element) => element.validity.valueMissing"),
              "The mount form did not require a destination")
        page.keyboard.press("Escape")


def test_PRFP_12(bench, page):
    """Save a managed file mount and close its dashboard dialog."""
    destination = "/tmp/config-test.txt"
    save_file_mount(bench, page, "File mount", {"Destination Path": destination, "Content": "fixture\n"},
                    "Add file", destination)


def test_PRFP_13(bench, page):
    """Save a host file mount and close its dashboard dialog while preserving the original file."""
    with TemporaryDirectory(prefix="bench-host-", dir="/tmp") as directory:
        folder = Path(directory)
        folder.chmod(0o755)
        source = folder / "fixture.txt"
        source.write_text("fixture\n")
        source.chmod(0o644)
        destination = "/tmp/host-test.txt"
        save_file_mount(bench, page, "Host file mount", {"Host File Path": str(source), "Destination Path": destination},
                        "Add host file", destination)
        check(source.read_text() == "fixture\n", "Saving or deleting the mount changed the original file")


def test_PRFP_14(bench, page):
    """Save a directory mount and close its dashboard dialog while preserving the original directory."""
    with TemporaryDirectory(prefix="bench-directory-", dir="/tmp") as directory:
        folder = Path(directory)
        folder.chmod(0o755)
        source = folder / "fixture.txt"
        source.write_text("fixture\n")
        destination = "/tmp/directory-test"
        save_file_mount(bench, page, "Directory mount", {"Source Directory": str(folder), "Destination Directory": destination},
                        "Add directory", destination)
        check(source.read_text() == "fixture\n", "Saving or deleting the mount changed the original directory")


def test_PRFP_15(bench, page):
    """Show the existing volume backup schedule and update it from the add dialog."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        storages = route + "/storages"
        bench.step = "Create a volume and one disabled schedule through the API"
        bench.api("POST", storages, 201, {"type": "persistent", "name": name(), "mount_path": "/backup-test"})
        storage = next(row for row in bench.api("GET", storages)["persistent_storages"]
                       if row["mount_path"] == "/backup-test")
        schedule = f"{storages}/{storage['uuid']}/backups"
        original = bench.api("PUT", schedule, 201, {"frequency": "0 1 * * *", "enabled": False})
        try:
            bench.step = "Open the Add schedule dialog and find the existing schedule notice"
            opened(page, path + "/backups")
            button(page, "Add").click()
            dialog = page.get_by_role("dialog", name="New scheduled backup", exact=True)
            shown(dialog.get_by_text("This target already has a backup schedule", exact=True),
                  "the duplicate schedule notice")
            link = shown(dialog.get_by_role("link", name="existing schedule", exact=True), "the existing schedule link")
            check(urlsplit(link.get_attribute("href") or "").path == path + "/backups/" + original["uuid"],
                  "The notice links to a different schedule")
            bench.step = "Reject invalid cron syntax in the update dialog"
            frequency = field(page, "Frequency", dialog)
            frequency.fill("invalid")
            button(dialog, "Update schedule").click()
            shown(dialog.get_by_text(re.compile("valid cron|invalid cron", re.I)).filter(visible=True),
                  "the invalid frequency message")
            check(bench.api("GET", schedule)["frequency"] == "0 1 * * *", "The invalid edit changed the schedule")
            bench.step = "Update the frequency without creating a second schedule"
            frequency.fill("0 2 * * *")
            button(dialog, "Update schedule").click()
            wait(lambda: bench.api("GET", schedule)["frequency"] == "0 2 * * *", "the edited schedule in the API", 12)
            check(bench.api("GET", schedule)["uuid"] == original["uuid"], "The dashboard replaced the original schedule")
        finally:
            bench.api("DELETE", schedule)
        bench.step = "Confirm the schedule disappears from both interfaces"
        bench.api("GET", schedule, 404)
        opened(page, path + "/backups")
        shown(page.get_by_text("No scheduled backups", exact=True), "the empty backup list")


def test_PRFP_16(bench, page):
    """Roll a dashboard token and keep its entry while invalidating the old token."""
    tag = name()
    old = create_dashboard_token(bench, page, tag)
    new = None
    try:
        bench.step = "Open the roll dialog for the working token"
        check(token_status(bench, old) == 200, "The original token cannot read projects")
        token_action(page, tag, "Roll")
        confirm_token_action(page, "Roll API Token?", "Roll token", tag)
        bench.step = "Read the replacement token from the roll dialog"
        issued = page.get_by_role("dialog", name="Copy your token", exact=True)
        new = shown(issued.get_by_role("textbox"), "the replacement token field").input_value()
        button(issued, "Done").click()
        bench.step = "Check that only the replacement token can read projects"
        check(new != old, "Rolling the token did not issue a replacement")
        check(token_status(bench, old) in (401, 403), "The old token still works after rolling it")
        check(token_status(bench, new) == 200, "The rolled token cannot read projects")
        check(page.get_by_text(tag, exact=True).filter(visible=True).count() == 1, "Rolling changed the token list entry")
    finally:
        revoke_dashboard_token(bench, page, tag)
        if new:
            wait(lambda: token_status(bench, new) in (401, 403), "the revoked replacement token to be refused", 12)


def test_PRFP_17(bench, page):
    """Keep resource catalog search active across list and grid views and reload the selected view."""
    if not bench.php and os.environ.get("DATABASE") == "sqlite":
        pytest.skip("Known Go/SQLite issue #13207 prevents opening the resource catalog")
    host(bench)
    project = bench.project()
    try:
        env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
        path = f"/project/{project}/environment/{env}/new"
        bench.step = "Open the resource catalog and search for Docker Image"
        opened(page, path)
        search = shown(page.get_by_placeholder("Search resources", exact=True), "the resource catalog search")
        search.fill("Docker Image")
        entry = page.get_by_text("Docker Image", exact=True).filter(visible=True)
        shown(entry, "the Docker Image resource type")
        bench.step = "Switch to the other view and keep the search applied"
        list_view = page.get_by_role("button", name="List view", exact=True).filter(visible=True).count() > 0
        target, reverse = ("List view", "Grid view") if list_view else ("Grid view", "List view")
        button(page, target).click()
        button(page, reverse)
        shown(entry, "the matching resource in the new view")
        check(search.input_value() == "Docker Image", "Changing layout cleared the search")
        bench.step = "Show the empty result and reload the chosen view"
        search.fill(name())
        shown(page.get_by_text("No resources found", exact=True), "the empty catalog result")
        opened(page, path)
        button(page, reverse)
        bench.step = "Restore the original catalog view"
        button(page, reverse).click()
        button(page, target)
    finally:
        remove(bench, project)

def test_PRFP_28(bench, page):
    """Keep the new database backup dialog open so an invalid schedule can be corrected."""
    with resource(bench, "databases/postgresql", image="postgres:15.15-alpine") as (route, path):
        endpoint = route + "/backups"
        bench.step = "Submit a new database backup with invalid cron syntax"
        opened(page, path + "/backups")
        dialog = page.locator('[role="dialog"][aria-label="New Scheduled Backup"]')
        open_page_dialog(page, dialog, "+ Add")
        field(page, "Frequency", dialog).fill("invalid")
        messages = ("Invalid Cron / Human expression.",)
        is_open, feedback, state = invalid_submit(page, dialog, "Add schedule", "/backups", messages)
        values, retained = observe_form_values(page, dialog, "+ Add", {"Frequency": "invalid"}, is_open)
        state += f"; {values}"
        check(not bench.api("GET", endpoint), "An invalid backup schedule was saved. " + state)
        check(is_open and feedback and retained, state)
        bench.step = "Correct the frequency and compare the created schedule with the API"
        frequency = "0 1 * * *"
        field(page, "Frequency", dialog).fill(frequency)
        button(dialog, "Add schedule").click()
        uuid = wait(lambda: next((row["uuid"] for row in bench.api("GET", endpoint)
                                  if row["frequency"] == frequency), None), "the corrected backup schedule", 12)
        bench.api("DELETE", f"{endpoint}/{uuid}")


def test_PRFP_29(bench, page):
    """Keep the new environment variable dialog open when its name already exists."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        endpoint = route + "/envs"
        key = "BENCH_DUPLICATE"
        bench.api("POST", endpoint, 201, {"key": key, "value": "original", "is_runtime": True})
        before = sorted(bench.api("GET", endpoint), key=lambda row: row["uuid"])
        bench.step = "Try adding a duplicate key from the environment variable dialog"
        opened(page, path + "/environment-variables")
        dialog = page.locator('[role="dialog"][aria-label="New Environment Variable"]')
        open_page_dialog(page, dialog, "Add")
        field(page, "Name", dialog).fill(key)
        field(page, "Value", dialog).fill("replacement")
        messages = ("Environment variable already exists.", "Environment variable already exists")
        is_open, feedback, state = invalid_submit(page, dialog, "Add variable", "/environment-variables", messages)
        values, retained = observe_form_values(page, dialog, "Add", {"Name": key, "Value": "replacement"}, is_open)
        state += f"; {values}"
        after = sorted(bench.api("GET", endpoint), key=lambda row: row["uuid"])
        check(after == before, "The duplicate changed the environment variable rows. " + state)
        check(is_open and feedback and retained, state)
        bench.step = "Correct the duplicate key and verify the new variable"
        field(page, "Name", dialog).fill("BENCH_CORRECTED")
        button(dialog, "Add variable").click()
        wait(lambda: any(row["key"] == "BENCH_CORRECTED" and row["value"] == "replacement"
                         for row in bench.api("GET", endpoint)), "the corrected variable in the API", 12)


def test_PRFP_18(bench, page):
    """Normalize trusted proxy names on save and retain the prior setting after invalid input."""
    path = "/settings/advanced"
    bench.step = "Open the trusted proxy setting"
    opened(page, path)
    setting = field(page, "Trusted proxies")
    original = setting.input_value()
    baseline = "fixture-proxy,192.0.2.0/24"

    def save():
        action = page.locator(".is-dirty button").filter(has_text="Save changes").filter(visible=True)
        shown(action, "the advanced settings save button").click()

    try:
        bench.step = "Save a proxy hostname and documentation subnet"
        setting.fill(" FIXTURE-PROXY. , fixture-proxy, 192.0.2.0/24 ")
        save()
        wait(lambda: setting.input_value() == baseline, "the normalized proxy list after save", 12)
        opened(page, path)
        check(setting.input_value() == baseline, "The normalized proxy list was lost after reload")
        bench.step = "Reject a malformed proxy entry"
        setting.fill("not a hostname")
        save()
        shown(page.get_by_text(re.compile("invalid trusted prox", re.I)).filter(visible=True),
              "the invalid proxy entry error")
        opened(page, path)
        check(setting.input_value() == baseline, "The rejected edit changed the proxy list")
    finally:
        bench.step = "Restore the prior trusted proxy setting"
        opened(page, path)
        if setting.input_value() != original:
            setting.fill(original)
            save()
            wait(lambda: not page.locator(".is-dirty button").filter(has_text="Save changes").count(),
                 "the restored setting to save", 12)


def test_PRFP_19(bench, page):
    """Persist the dashboard order of two starred application cards after a drag."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (one, one_path), \
         resource(bench, "applications/dockerimage", **app_settings()) as (two, two_path):
        labels = [bench.api("GET", route)["name"] for route in (one, two)]
        bench.step = "Star two applications via their application pages"
        for path in (one_path, two_path):
            opened(page, path)
            button(page, "Star").click()
            button(page, "Unstar")
        page.emulate_media(reduced_motion="reduce")
        page.set_viewport_size({"width": 900, "height": 1250})
        opened(page, "/")

        def cards():
            return [label for label in page.locator("article[data-star-id] a").evaluate_all(
                "(links) => links.map(link => link.getAttribute('aria-label').replace(/^Open /, ''))")
                if label in labels]

        try:
            first, second = wait(lambda: order if len(order := cards()) == 2 else None,
                                 "both starred applications on the dashboard", 12)
            card = page.locator("article[data-star-id]").filter(has=page.get_by_role("link", name="Open " + first))
            second_card = page.locator("article[data-star-id]").filter(has=page.get_by_role("link", name="Open " + second))
            expected_ids = [int(second_card.get_attribute("data-star-id")), int(card.get_attribute("data-star-id"))]
            handle = button(page, "Move " + second)
            card.scroll_into_view_if_needed()
            handle.scroll_into_view_if_needed()
            source, target = handle.bounding_box(), card.bounding_box()
            check(source and target, "The starred cards could not be positioned for dragging")
            bench.step = "Drag the second starred card before the first"
            def reorder_payload(request):
                if request.method != "POST":
                    return None
                if request.url.endswith("/dashboard/stars/order"):
                    return request.post_data_json.get("starIds")
                if "/livewire/" in request.url:
                    for component in request.post_data_json.get("components", []):
                        for call in component.get("calls", []):
                            if call.get("method") == "reorderStars":
                                return call["params"][0]
                return None

            x, y = source["x"] + source["width"] / 2, source["y"] + source["height"] / 2
            page.mouse.move(x, y)
            try:
                with page.expect_response(lambda reply: reorder_payload(reply.request) is not None,
                                          timeout=12000) as pending:
                    page.mouse.down()
                    try:
                        page.mouse.move(x + 12, y, steps=3)
                        page.mouse.move(target["x"] + target["width"] / 4, target["y"] + target["height"] / 4, steps=18)
                    finally:
                        page.mouse.up()
            except BrowserTimeout:
                raise CheckFailed("The pointer drag produced no reorder response") from None
            check(pending.value.ok, "The dashboard rejected the reorder request")
            sent = reorder_payload(pending.value.request)
            check([int(item) for item in sent if int(item) in expected_ids] == expected_ids,
                  "The drag sent the reorder request with the original card order")
            wait(lambda: cards() == [second, first], "the reversed order on the dashboard", 12)
            bench.step = "Reload and verify the saved card order"
            opened(page, "/")
            wait(lambda: cards() == [second, first], "the reversed order after reload", 12)
        finally:
            bench.step = "Remove the two test stars"
            for label in labels:
                action = page.get_by_role("button", name="Unstar " + label, exact=True)
                if action.count():
                    action.click()
                    wait(lambda: label not in cards(), "the removed card to disappear", 12)

CLOUD_SCRIPTS = "/security/cloud-init-scripts"
CLOUD_API = "cloud-init-scripts"
CLOUD_TEXT = "#cloud-config\nruncmd: []"


def fixture_script(bench, label):
    return CLOUD_API + "/" + bench.api("POST", CLOUD_API, 201, {"name": label, "script": CLOUD_TEXT})["uuid"]


def test_PRFP_20(bench, page):
    """Close the new cloud-init script dialog after saving and show the script in the list."""
    title = name()
    bench.step = "Open the New Cloud-Init Script dialog"
    opened(page, CLOUD_SCRIPTS)
    button(page, "New script").click()
    dialog = page.get_by_role("dialog", name="New Cloud-Init Script", exact=True)
    field(page, "Script name", dialog).fill(title)
    field(page, "Script content", dialog).fill(CLOUD_TEXT)
    button(dialog, "Create script").click()

    def saved():
        return next((row for row in bench.api("GET", CLOUD_API) if row["name"] == title), None)

    bench.step = "Verify the saved cloud-init script through the API"
    wait(saved, "the saved cloud-init script", 12)
    try:
        bench.step = "Check that the cloud-init creation dialog closed"
        try:
            dialog.wait_for(state="hidden", timeout=3500)
        except BrowserTimeout:
            bench.step = "Check what Create script does after the successful save leaves the dialog open"
            name_field = field(page, "Script name", dialog)
            script_field = field(page, "Script content", dialog)
            blank = not name_field.input_value() and not script_field.input_value()
            required = name_field.evaluate("(element) => element.validity.valueMissing") or script_field.evaluate(
                "(element) => element.validity.valueMissing")
            button(dialog, "Create script").click()
            second = [item for item in bench.api("GET", CLOUD_API) if item["name"] == title]
            state = "cleared" if blank else "retained"
            result = "one matching script" if len(second) == 1 else "unexpected matching script count"
            constraint = "required field empty" if required else "no empty required field"
            raise CheckFailed(f"The script saved in the API, but the creation dialog stayed open. "
                              f"Fields {state}, {constraint}; second click left {result}.") from None
        shown(page.get_by_text(title, exact=True), "the new script in the dashboard list")
    finally:
        for item in bench.api("GET", CLOUD_API):
            if item["name"] == title:
                bench.api("DELETE", CLOUD_API + "/" + item["uuid"])


def test_PRFP_21(bench, page):
    """Update a cloud-init script and refresh its name in the list without a page reload."""
    before, after = name(), name()
    route = fixture_script(bench, before)
    try:
        bench.step = "Edit a saved cloud-init script from the list"
        opened(page, CLOUD_SCRIPTS)
        button(page, "Edit " + before).click()
        dialog = page.get_by_role("dialog", name="Edit Cloud-Init Script", exact=True)
        field(page, "Script name", dialog).fill(after)
        button(dialog, "Save changes").click()
        wait(lambda: bench.api("GET", route)["name"] == after, "the updated script name in the API", 12)
        bench.step = "Check that the list uses the saved name without reloading"
        if dialog.is_visible():
            page.keyboard.press("Escape")
        shown(page.get_by_text(after, exact=True).filter(visible=True), "the renamed script row")
        check(not page.get_by_text(before, exact=True).filter(visible=True).count(),
              "The old script name is still in the list")
    finally:
        bench.api("DELETE", route)


def visible_dialogs(page):
    allowed = {"Confirm Script Deletion?", "Edit Cloud-Init Script", "Delete scheduled task?",
               "Edit scheduled task", "Delete backup schedule?", "New project", "Global search",
               "Search", "New scheduled task", "New Scheduled Backup", "New Environment Variable"}
    labels = page.locator('[role="dialog"]:visible').evaluate_all(
        "dialogs => dialogs.map(dialog => dialog.getAttribute('aria-label') || "
        "document.getElementById(dialog.getAttribute('aria-labelledby'))?.textContent?.trim() || '')")
    return ", ".join(label if label in allowed else "other or unnamed" for label in labels) or "none"


def confirmation_dialog(page, title):
    # Alpine and Svelte both set aria-label. A nested trap can exclude the confirmation from role queries.
    dialog = page.locator(f'[role="dialog"][aria-label="{title}"]:visible')
    try:
        return shown(dialog, title)
    except CheckFailed:
        raise CheckFailed(f"The confirmation did not become visible. Visible dialogs: {visible_dialogs(page)}") from None


def editable_confirmation(dialog):
    return dialog.locator('input[type="text"]:not([readonly])').filter(visible=True)


def confirmation_state(dialog):
    return dialog.evaluate(r"""dialog => {
        const displayed = dialog.querySelector('input[aria-label="Text to type"]');
        const input = Array.from(dialog.querySelectorAll('input[type="text"]:not([readonly])'))
            .find(node => node.getClientRects().length);
        const data = input && window.Alpine?.$data(input);
        const want = data?.confirmationText;
        const typed = input?.value ?? '';
        const shown = displayed?.value ?? '';
        const safe = typeof want === 'string' && /^[a-zA-Z0-9_.\s-]*$/.test(want)
            ? JSON.stringify(want) : '[unavailable or outside fixture format]';
        const tracked = data?.userConfirmationText;
        return 'displayed length ' + shown.length + ', typed length ' + typed.length
            + ', Alpine expected length ' + (want?.length ?? 'unavailable')
            + ', Alpine typed length ' + (tracked?.length ?? 'unavailable')
            + ', Alpine confirmationText ' + safe
            + ', displayed matches Alpine ' + (shown === want)
            + ', typed matches Alpine ' + (typed === want)
            + ', typed model matches Alpine ' + (typeof want === 'string' && tracked === want)
            + ', trim matches Alpine ' + (typeof want === 'string' && typed.trim() === want.trim())
            + ', step ' + (data?.step ?? 'unavailable')
            + ', submitting ' + (data?.submitting ?? 'unavailable');
    }""")


def reply_to_confirmation(page, dialog, fallback):
    text = editable_confirmation(dialog)
    displayed = dialog.locator('input[aria-label="Text to type"]').filter(visible=True)
    expected = displayed.first.input_value() if displayed.count() else fallback
    if text.count():
        text.first.fill("")
        text.first.press_sequentially(expected, delay=20)
    if re.fullmatch(r"[a-zA-Z0-9_.-]+", expected):
        result = "matches" if expected == fallback else "differs from"
        return f"displayed confirmation text {expected} {result} API name {fallback}"
    return "displayed confirmation text contains characters outside the fixture name format"


def confirm_named_delete(page, title, action, value):
    dialog = confirmation_dialog(page, title)
    reply_to_confirmation(page, dialog, value)
    submit = dialog.locator("button").filter(has_text=re.compile(r"^\s*" + re.escape(action) + r"\s*$")).filter(visible=True)
    shown(submit, "the final confirmation button").click()


def observed_toast(page, messages, *, fresh=False):
    selector = '[aria-label="Notifications"] .toast-card'
    if fresh:
        selector += ':not([data-probe-old-toast])'
    rendered = page.locator(selector).filter(visible=True).all_text_contents()
    return next((message for message in messages if any(message in item for item in rendered)),
                "other visible toast" if rendered else "none")


def redirect_after_delete(bench, page, endpoint, expected, messages):
    toast = observed_toast(page, messages)
    try:
        page.wait_for_url(lambda url: urlsplit(url).path.rstrip("/") == expected.rstrip("/"), timeout=12000)
        wait(lambda: bench.http.get(endpoint).status_code == 404, "the deleted record in the API", 5)
    except (BrowserTimeout, CheckFailed):
        code = bench.http.get(endpoint).status_code
        end_toast = observed_toast(page, messages)
        if end_toast != "none":
            toast = end_toast
        current = urlsplit(page.url)
        path = re.sub(r"[a-z0-9_-]{18,}", "[fixture-id]", current.path, flags=re.I)
        query = " with query" if current.query else ""
        raise CheckFailed(f"Final URL path {path}{query}. Record GET HTTP {code}. "
                          f"Toast: {toast}. Visible dialogs: {visible_dialogs(page)}") from None


def test_PRFP_22(bench, page):
    """Delete a cloud-init script from its list dialog and remove the row without reloading."""
    title = name()
    route = fixture_script(bench, title)
    try:
        bench.step = "Open the script editor and confirm deletion"
        opened(page, CLOUD_SCRIPTS)
        button(page, "Edit " + title).click()
        editor = page.get_by_role("dialog", name="Edit Cloud-Init Script", exact=True)
        button(editor, "Delete").click()
        bench.step = "Observe the cloud-init confirmation after clicking Delete"
        confirm_named_delete(page, "Confirm Script Deletion?", "Delete script", title)
        bench.step = "Check the API and the list after deletion"
        wait(lambda: bench.http.get(route).status_code == 404, "the deleted script in the API", 12)
        wait(lambda: not editor.is_visible() and not page.get_by_text(title, exact=True).filter(visible=True).count(),
             "the editor to close and the deleted script row to disappear", 12)
    finally:
        if bench.http.get(route).status_code == 200:
            bench.api("DELETE", route)


def test_PRFP_23(bench, page):
    """Return to the cloud-init script list after deleting a script from its detail page."""
    title = name()
    route = fixture_script(bench, title)
    try:
        bench.step = "Open the script directly and confirm deletion"
        opened(page, CLOUD_SCRIPTS + "/" + route.split("/")[-1])
        button(page, "Delete").click()
        confirm_named_delete(page, "Confirm Script Deletion?", "Delete script", title)
        bench.step = "Check that deletion returns from the detail page to the list"
        redirect_after_delete(bench, page, route, CLOUD_SCRIPTS, ("Cloud-init script deleted successfully.",))
        check(not page.get_by_text(title, exact=True).filter(visible=True).count(), "The list still shows the deleted script")
    finally:
        if bench.http.get(route).status_code == 200:
            bench.api("DELETE", route)


def invalid_submit(page, dialog, submit, route, messages):
    page.locator('[aria-label="Notifications"] .toast-card').evaluate_all(
        "(toasts) => toasts.forEach(toast => toast.setAttribute('data-probe-old-toast', ''))")
    try:
        with page.expect_response(lambda reply: reply.request.method == "POST"
                                  and ("/livewire/" in reply.url or route in reply.url),
                                  timeout=8000) as pending:
            button(dialog, submit).click()
        response = f"HTTP {pending.value.status}"
    except BrowserTimeout:
        response = "no submit response"
    toast = observed_toast(page, messages, fresh=True)
    # Pump browser events until exit transitions and asynchronously rendered validation finish.
    page.wait_for_timeout(1100)
    try:
        page.locator('[aria-label="Notifications"] .toast-card:not([data-probe-old-toast]):visible').first.wait_for(timeout=1800)
    except BrowserTimeout:
        pass
    was_open = dialog.is_visible()
    settled_toast = observed_toast(page, messages, fresh=True)
    if settled_toast != "none":
        toast = settled_toast
    fields = dialog.get_by_text(re.compile(r"invalid|must be|required|already exists|valid cron", re.I)).filter(visible=True)
    error = fields.count() > 0
    state = (f"dialog {'visible' if was_open else 'closed'}, {response}, toast {toast}, "
             f"field error {'visible' if error else 'none visible'}")
    return was_open, error or toast in messages, state


def open_page_dialog(page, dialog, trigger):
    opener = page.locator('button[type="button"]:visible').filter(
        has_text=re.compile(r"^\s*" + re.escape(trigger) + r"\s*$"))
    shown(opener, "the page's dialog opener").click()
    dialog.wait_for(state="visible", timeout=7000)


def observe_form_values(page, dialog, opener, expected, was_open):
    if not was_open:
        try:
            open_page_dialog(page, dialog, opener)
        except (BrowserTimeout, CheckFailed):
            return "manual reopen failed; visible dialogs " + visible_dialogs(page), False
    phase = "still open" if was_open else "after manual reopen"
    try:
        unchanged = [key for key, value in expected.items() if field(page, key, dialog).input_value() == value]
    except (BrowserTimeout, CheckFailed):
        return f"fields unavailable {phase}; visible dialogs {visible_dialogs(page)}", False
    changed = [key for key in expected if key not in unchanged]
    return (f"{phase}: retained {', '.join(unchanged) or 'none'}, changed {', '.join(changed) or 'none'}",
            not changed)


def test_PRFP_24(bench, page):
    """Keep the scheduled task dialog open with the entered values after validation fails."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        endpoint = route + "/scheduled-tasks"
        label = name()
        opened(page, path + "/scheduled-tasks")
        dialog = page.locator('[role="dialog"][aria-label="New scheduled task"]')
        open_page_dialog(page, dialog, "Add task")
        results = []
        valid = True
        for scenario, title, frequency in (("invalid schedule", label, "invalid"), ("empty name", "", "0 1 * * *")):
            bench.step = f"Submit the scheduled task with an {scenario}"
            if not dialog.is_visible():
                opened(page, path + "/scheduled-tasks")
                open_page_dialog(page, dialog, "Add task")
            field(page, "Name", dialog).fill(title)
            field(page, "Command", dialog).fill("true")
            field(page, "Schedule", dialog).fill(frequency)
            messages = ("Invalid Cron / Human expression.", "The name field is required.", "The name is required.")
            is_open, feedback, state = invalid_submit(page, dialog, "Add task", "/scheduled-tasks", messages)
            values, retained = observe_form_values(page, dialog, "Add task",
                                                   {"Name": title, "Command": "true", "Schedule": frequency}, is_open)
            results.append(f"{scenario}: {state}; {values}")
            valid = valid and is_open and feedback and retained
        check(not bench.api("GET", endpoint), "An invalid task was saved. " + " | ".join(results))
        bench.step = "Check both invalid submissions and their retained values"
        check(valid, " | ".join(results))
        field(page, "Name", dialog).fill(label)
        button(dialog, "Add task").click()
        bench.step = "Check the new task row and close state"
        shown(page.get_by_text(label, exact=True).filter(visible=True), "the scheduled task in the list")
        rows = [item for item in bench.api("GET", endpoint) if item["name"] == label]
        check(len(rows) == 1 and rows[0]["frequency"] == "0 1 * * *", "The API did not list one corrected task")
        check(not dialog.is_visible(), "The task saved but its creation dialog stayed open")


def test_PRFP_25(bench, page):
    """Delete a scheduled task from its edit dialog and refresh the list in place."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        endpoint = route + "/scheduled-tasks"
        label = name()
        task = bench.api("POST", endpoint, 201,
                         {"name": label, "command": "true", "frequency": "0 1 * * *", "enabled": False})["uuid"]
        bench.step = "Open the task editor and its delete confirmation"
        opened(page, path + "/scheduled-tasks")
        shown(page.get_by_text(label, exact=True), "the fixture task row").click()
        editor = page.get_by_role("dialog", name="Edit scheduled task", exact=True)
        button(editor, "Danger Zone").click()
        button(editor, "Delete task").click()
        bench.step = "Observe the scheduled task confirmation after clicking Delete task"
        confirm_named_delete(page, "Delete scheduled task?", "Permanently delete", label)
        bench.step = "Verify the task deletion refreshes the open task list"
        wait(lambda: not any(row["uuid"] == task for row in bench.api("GET", endpoint)),
             "the task deletion in the API", 12)
        wait(lambda: not editor.is_visible() and not page.get_by_text(label, exact=True).filter(visible=True).count(),
             "the task dialog and row to disappear", 12)


def observe_volume_confirmation(page, dialog):
    shown_text = shown(dialog.locator('input[aria-label="Text to type"]').filter(visible=True),
                       "the displayed volume name at confirmation step 2")
    expected = shown_text.input_value()
    text = shown(editable_confirmation(dialog), "the editable volume name at confirmation step 2")
    check(re.fullmatch(r"[a-zA-Z0-9_.-]+", expected), "The displayed confirmation is outside the fixture name format")
    requests = []

    def observe(request):
        if request.method == "POST" and "/livewire/" in urlsplit(request.url).path:
            requests.append(1)

    def snapshot(at):
        if not text.count():
            return f"{at} editable field absent, Livewire requests {len(requests)}"
        active = text.evaluate("""input => {
            const current = document.activeElement;
            return current === input ? 'editable confirmation' : (current?.tagName ?? 'none');
        }""")
        typed = text.input_value()
        val = repr(typed) if re.fullmatch(r"[a-zA-Z0-9_.-]*", typed) else "[outside fixture format]"
        return f"{at} focus {active}, value {val}, length {len(typed)}, Livewire requests {len(requests)}"

    observations = []
    page.on("request", observe)
    try:
        for mode in ("fill", "keys"):
            requests.clear()
            samples = [snapshot("initial")]
            text.fill("")
            text.focus()
            samples.append(snapshot("before"))
            if mode == "fill":
                text.fill(expected)
            else:
                text.press_sequentially(expected, delay=20)
            for delay, at in ((100, "100 ms"), (900, "1 s"), (2000, "3 s")):
                page.wait_for_timeout(delay)
                samples.append(snapshot(at))
            observations.append(mode + ": " + "; ".join(samples))
    finally:
        page.remove_listener("request", observe)
    return " | ".join(observations)


def test_PRFP_26(bench, page, capsys):
    """Return to the application's backup list after deleting a volume backup schedule."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        storages = route + "/storages"
        bench.api("POST", storages, 201, {"type": "persistent", "name": name(), "mount_path": "/backup-delete"})
        storage = next(row for row in bench.api("GET", storages)["persistent_storages"]
                       if row["mount_path"] == "/backup-delete")
        endpoint = f"{storages}/{storage['uuid']}/backups"
        backup = bench.api("PUT", endpoint, 201, {"frequency": "0 1 * * *", "enabled": False})
        target = path + "/backups"
        try:
            bench.step = "Open the backup schedule danger page and confirm deletion"
            opened(page, f"{target}/{backup['uuid']}/danger")
            button(page, "Delete schedule").click()
            dialog = confirmation_dialog(page, "Delete backup schedule?")
            next_step = dialog.get_by_role("button", name="Continue", exact=True).filter(visible=True)
            if next_step.count() and not editable_confirmation(dialog).count():
                next_step.first.click()
            if bench.php:
                bench.step = "Measure focus and field values after filling and typing the volume name"
                timing = observe_volume_confirmation(page, dialog)
                with capsys.disabled():
                    print("PRFP-26 " + timing)
                comparison = timing + ". " + confirmation_state(dialog)
            else:
                comparison = reply_to_confirmation(page, dialog, storage["name"])
            action = dialog.get_by_role("button", name=re.compile(r"^(Continue|Confirm)$")).filter(visible=True)
            submit = shown(action, "the schedule confirmation button")
            try:
                wait(submit.is_enabled, "the enabled schedule confirmation button", 4)
            except CheckFailed:
                raise CheckFailed(f"The schedule confirmation button stayed disabled; {comparison}. "
                                  + confirmation_state(dialog)) from None
            try:
                submit.click(timeout=6500)
            except BrowserTimeout:
                raise CheckFailed(f"The schedule confirmation button could not be clicked; {comparison}. "
                                  f"Visible dialogs: {visible_dialogs(page)}. " + confirmation_state(dialog)) from None
            password = dialog.get_by_label("Your Password", exact=True).filter(visible=True)
            wait(lambda: password.count() or not dialog.is_visible(), "the password step or the closed confirmation", 8)
            if password.count():
                password.first.fill(os.environ["BENCH_PASSWORD"])
                button(dialog, "Confirm").click()
            bench.step = "Compare the deleted schedule with the browser redirect"
            redirect_after_delete(bench, page, endpoint, target, ("Storage backup schedule deleted.",))
        finally:
            if bench.http.get(endpoint).status_code == 200:
                bench.api("DELETE", endpoint)


def test_PRFP_27(bench, page):
    """Open the project creation dialog from the command palette and navigate to the new project."""
    if not bench.php and os.environ.get("DATABASE") == "sqlite":
        pytest.skip("Known Go/SQLite issue #13207 affects project creation")
    title = name()
    bench.step = "Open the project creation command in global search"
    opened(page, "/")
    page.keyboard.press("/")
    search = shown(page.get_by_placeholder(re.compile("^Search resources")), "the global search field")
    search.fill("new")
    action = page.locator(".search-result-item").filter(has=page.get_by_text("Project", exact=True)).filter(visible=True)
    shown(action, "the Project quick action").click()
    bench.step = "Wait for the project creation dialog from the command palette"
    try:
        dialog = shown(page.get_by_role("dialog", name="New project", exact=True), "the project creation dialog")
    except CheckFailed:
        palette = "visible" if search.is_visible() else "closed"
        raise CheckFailed(f"The project dialog did not open. Palette {palette}. Visible dialogs: {visible_dialogs(page)}") from None
    field(page, "Name", dialog).fill(title)
    with page.expect_response(lambda reply: reply.request.method == "POST"
                              and ("/livewire/" in reply.url or reply.url.endswith("/shell/search/project")),
                              timeout=12000) as creation:
        button(dialog, "Create project").click()

    def created():
        return next((item["uuid"] for item in bench.api("GET", "projects") if item["name"] == title), None)

    bench.step = "Verify the project and its production environment through the API"
    project = wait(created, "the created project", 12)
    try:
        environments = bench.api("GET", f"projects/{project}/environments")
        check(any(item["name"] == "production" for item in environments), "The created project has no production environment")
        try:
            page.wait_for_url(lambda url: urlsplit(url).path.startswith(f"/project/{project}"), timeout=12000)
        except BrowserTimeout:
            response = creation.value
            destination = "not inspected on PHP"
            if not bench.php:
                body = response.json()
                redirect = urlsplit(body.get("redirect", "")).path
                destination = ("expected project" if redirect.startswith(f"/project/{project}") else
                               "different location" if redirect else "no redirect")
            raise CheckFailed("The project exists in the API, but the browser did not open it. "
                              f"Create HTTP {response.status}, response location {destination}. "
                              f"Visible dialogs: {visible_dialogs(page)}") from None
    finally:
        remove(bench, project)

def test_PRFP_30(bench, page):
    """Enable a resource deletion confirmation by typing the displayed fixture name."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        label = bench.api("GET", route)["name"]
        bench.step = "Open the application delete confirmation as a control"
        opened(page, path + "/danger")
        shown(page.get_by_role("button", name=re.compile(r"^Delete application$", re.I)).filter(visible=True),
              "the Delete application button").click()
        dialog = page.locator('[role="dialog"]:visible').last
        if not editable_confirmation(dialog).count():
            button(dialog, "Continue").click()
        text = shown(editable_confirmation(dialog), "the editable application confirmation text")
        text.press_sequentially("incorrect-fixture-name", delay=15)
        submit = shown(dialog.get_by_role("button", name=re.compile(r"^(Continue|Confirm|Permanently delete)$", re.I)),
                       "the final application confirmation button")
        check(submit.is_disabled(), "The control accepted incorrect confirmation text")
        bench.step = "Type the displayed application name and compare the confirmation state"
        comparison = reply_to_confirmation(page, dialog, label)
        try:
            wait(submit.is_enabled, "the enabled application confirmation control", 5)
        except CheckFailed:
            raise CheckFailed(comparison + ". " + confirmation_state(dialog)) from None
        page.keyboard.press("Escape")
        bench.api("GET", route)


def save_dirty(page):
    action = page.locator(".is-dirty button").filter(has_text="Save changes").filter(visible=True)
    shown(action, "the form save button").click()


def test_PRFP_31(bench, page):
    """Save custom Docker build options in the dashboard and preserve them after rejecting an unsupported option."""
    dockerfile = encoded("FROM nginx:1.29.4-alpine\nEXPOSE 80\n")
    with resource(bench, "applications/dockerfile", dockerfile=dockerfile, autogenerate_domain=False) as (route, path):
        bench.step = "Edit custom Docker build options in the application form"
        opened(page, path)
        options = field(page, "Custom Docker build options")
        valid = '--label "fixture.build=dashboard"'
        options.fill(valid)
        save_dirty(page)
        wait(lambda: bench.api("GET", route).get("custom_docker_build_options") == valid,
             "the saved Docker build options in the API", 12)
        bench.step = "Reject an unsupported Docker build option"
        options.fill("--not-a-build-option")
        save_dirty(page)
        shown(page.get_by_text(re.compile("not supported|unsupported|not allowed", re.I)).filter(visible=True),
              "the build option validation message")
        check(bench.api("GET", route).get("custom_docker_build_options") == valid,
              "The unsupported option changed the saved options")


def test_PRFP_32(bench, page):
    """Save a Gotify deployment event in the dashboard and read the same choice through the API."""
    route = "notifications/gotify"
    setting = "deployment_success_gotify_notifications"
    original = bool(bench.api("GET", route)[setting])
    path = "/notifications/gotify"

    def toggle():
        choice = shown(page.locator('[id="gotify-deployments-events-trigger"]'), "the Gotify deployment events selector")
        choice.click()
        option = shown(page.get_by_role("option", name="Deployment success", exact=True).filter(visible=True),
                       "the Deployment success event")
        option.click()

    try:
        bench.step = "Change the Gotify deployment notification event"
        opened(page, path)
        toggle()
        wait(lambda: bool(bench.api("GET", route)[setting]) != original, "the changed Gotify event in the API", 12)
        bench.step = "Reload and restore the old Gotify event choice"
        opened(page, path)
        toggle()
        wait(lambda: bool(bench.api("GET", route)[setting]) == original, "the restored Gotify event in the API", 12)
    finally:
        if bool(bench.api("GET", route)[setting]) != original:
            bench.api("PATCH", route, 200, {setting: original})


def test_PRFP_33(bench, page, capsys):
    """Create and remove a trusted publisher using preset issuer settings."""
    label = name()
    path = "/security/api-tokens"
    bench.step = "Open the new trusted publisher form and set its audience and subject"
    opened(page, path)
    button(page, "New trusted publisher").click()
    dialog = page.get_by_role("dialog", name="New trusted publisher", exact=True)
    dialog.get_by_placeholder("CI deployment token").fill(label)
    field(page, "Audience", dialog).fill("bench-ci")
    field(page, "Subject", dialog).fill("repo:fixture/bench:ref:refs/heads/main")
    field(page, "Token lifetime (minutes)", dialog).fill("20")
    bench.step = "Submit the publisher form and capture the create response"
    with page.expect_response(lambda reply: reply.request.method == "POST"
                              and ("/livewire/" in urlsplit(reply.url).path
                                   or urlsplit(reply.url).path.endswith("/security/api-tokens/publishers")),
                              timeout=12000) as pending:
        button(dialog, "Create publisher").click()
    answer = pending.value
    response_toast = "none in recognized response format"
    response_result = "no failure flag or field errors"
    if not bench.php:
        try:
            data = answer.json()
        except ValueError:
            response_result = "response was not JSON"
            data = {}
        if isinstance(data, dict):
            payload = data.get("toast")
            if isinstance(payload, dict):
                response_toast = ("Trusted publisher created." if "Trusted publisher created." in str(payload)
                                  else "error toast" if payload.get("type") == "error" else "other toast")
            if data.get("failed"):
                response_result = "failure flag"
            if isinstance(data.get("errors"), dict):
                allowed = {"description", "issuerPreset", "customIssuer", "audience", "subject",
                           "claims", "tokenTtlMinutes", "permissions", "scopeMode", "selectedScopes"}
                fields = sorted(allowed & data["errors"].keys())
                response_result = "field errors: " + (", ".join(fields) or "other fields")
    page.wait_for_timeout(1100)
    toast = observed_toast(page, ("Trusted publisher created.",))
    dialog_state = "visible" if dialog.is_visible() else "closed"
    heading = page.get_by_text(label, exact=True).filter(visible=True)
    bench.step = "Check whether the publisher list refreshes after creation"
    try:
        heading.first.wait_for(state="visible", timeout=9000)
        immediate = True
    except BrowserTimeout:
        immediate = False

    opened(page, path)
    after_reload = heading.count() > 0
    report = (f"Create HTTP {answer.status}, response {response_result}, response toast {response_toast}, "
              f"visible toast {toast}, dialog {dialog_state}, row before reload {'present' if immediate else 'absent'}, "
              f"row after reload {'present' if after_reload else 'absent'}")
    with capsys.disabled():
        print("PRFP-33 " + report)
    try:
        check(immediate and after_reload, report)
        row = heading.locator("xpath=../..")
        shown(row.get_by_text(re.compile("Tokens live 20 min")), "the saved token lifetime")
    finally:
        bench.step = "Remove the fixture publisher from the list"
        if after_reload:
            row = heading.locator("xpath=../..")
            button(row, "Delete").click()
            confirm_named_delete(page, "Delete trusted publisher?", "Delete publisher", label)
            wait(lambda: not heading.count(), "the removed publisher row", 12)


def test_PRFP_34(bench, page):
    """Show a database public-port finding and remove it when the public port is disabled."""
    with resource(bench, "databases/postgresql", image="postgres:15.15-alpine",
                  is_public=True, public_port=25413) as (route, path):
        database = bench.api("GET", route)
        label = database["name"]
        check(database["is_public"], "The API did not save the fixture's public port")
        title = "The database is configured with a public port"
        bench.step = "Find the stopped database's public-port setting on the Security dashboard"
        opened(page, "/dashboard/security")
        search = shown(page.get_by_placeholder("Search findings"), "the Security findings search")
        search.fill(label)
        row = page.locator(".security-fleet-grid.data-table-row").filter(
            has=page.get_by_role("link", name=label, exact=True))
        shown(row.get_by_text(title, exact=True), "the public database finding")
        check(urlsplit(row.get_by_role("link", name=label, exact=True).get_attribute("href") or "").path == path,
              "The finding links to a different database")
        bench.step = "Disable the public port and check the dashboard again"
        bench.api("PATCH", route, 200, {"is_public": False})
        opened(page, "/dashboard/security")
        search.fill(label)
        shown(page.get_by_text("No matching findings", exact=True), "the empty findings search")


def test_PRFP_35(bench, page):
    """Show the application readiness panel and handle an application with no domains."""
    with resource(bench, "applications/dockerimage", **app_settings()) as (route, path):
        bench.step = "Open application security for the application without a domain"
        check(not bench.api("GET", route).get("fqdn"), "The fixture application has a domain")
        opened(page, path + "/vulnerabilities")
        panel = page.locator("#post-quantum-section")
        shown(panel.get_by_text("Your browser", exact=True), "the browser readiness row")
        shown(panel.get_by_text("No domains.", exact=True), "the no-domain readiness state")
        bench.step = "Reload application security and confirm the no-domain state"
        opened(page, path + "/vulnerabilities")
        shown(panel.get_by_text("No domains.", exact=True), "the no-domain state after reload")


def test_PRFP_36(bench, page):
    """Show the server readiness panel and link to the same server's SSH key settings."""
    uuid = host(bench)
    path = f"/server/{uuid}"
    bench.step = "Open the server security readiness panel"
    opened(page, path + "/security")
    panel = page.locator("#server-post-quantum-section")
    for label in ("SSH server", "Host key", "Coolify key"):
        shown(panel.get_by_text(label, exact=True), "the " + label + " readiness row")
    bench.step = "Follow the SSH key settings link for the same server"
    link = shown(panel.locator('a[href$="/private-key"]'), "the SSH key settings link")
    check(urlsplit(link.get_attribute("href") or "").path == path + "/private-key", "The readiness panel links to a different server")
    link.click()
    page.wait_for_url(lambda url: urlsplit(url).path == path + "/private-key", timeout=12000)


def test_PRFP_37(bench, page):
    """Show the release default SQLite image and save an explicit image in the dashboard."""
    with resource(bench, "databases/sqlite") as (route, path):
        bench.step = "Compare the SQLite image in the dashboard and API"
        opened(page, path)
        image = field(page, "Image")
        default = "peakimages/sqlite:3.55.0-v0.4.0"
        check(image.input_value() == default and bench.api("GET", route)["image"] == default,
              "The dashboard and API did not show the release's SQLite image")
        bench.step = "Select the older SQLite image explicitly and reload the database page"
        chosen = "peakimages/sqlite:3.54.1-v0.3.0"
        image.fill(chosen)
        save_dirty(page)
        wait(lambda: bench.api("GET", route)["image"] == chosen, "the edited SQLite image in the API", 12)
        opened(page, path)
        check(image.input_value() == chosen, "The dashboard did not retain the selected SQLite image")


def test_PRFP_38(bench, page):
    """Read and reload the automatic update log on a server that supports it."""
    uuid = host(bench)
    bench.step = "Open the local server patching page"
    opened(page, f"/server/{uuid}/security/patches")
    trigger = page.get_by_role("button", name="Show update log", exact=True).filter(visible=True)
    if not trigger.count():
        bench.step = "Run a package metadata check to identify the runner's package manager"
        button(page, "Check for updates").click()
        try:
            trigger.first.wait_for(state="visible", timeout=45000)
        except BrowserTimeout:
            pytest.skip("The runner did not report an apt or dnf patch check result within 45 seconds")
    bench.step = "Read the automatic update timer and reload its log"
    trigger.click()
    timer = page.locator("pre").filter(has_text=re.compile(r"== Timers? ==")).filter(visible=True)
    shown(timer, "the timer section of the update log")
    button(page, "Reload update log").click()
    shown(timer, "the timer section after reloading the update log")
