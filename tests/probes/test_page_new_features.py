"""Compare dashboard actions with the API and the runner's Docker host."""
import subprocess
from contextlib import contextmanager

from ..bench import check, docker, name, open_screen, wait
from ..deployment import containers, encoded, queue
from ..running import IMAGE, inspect
from .test_new_features import resource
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


def new_file(page, filename):
    button(page, "New").click()
    button(page, "New file").click()
    page.locator("#newFileName").fill(filename)
    button(page, "Create file").click()


def test_PRFP_01(bench, page):
    """Create, rename and delete a file in the dashboard and check each change in Docker."""
    with file_browser(bench, page) as container:
        first, second = name() + ".txt", name() + " report.txt"
        bench.step = "Create a file through the dashboard"
        new_file(page, first)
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
        new_file(page, "missing-folder/invalid.txt")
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
        bench.step = "Search team deployments for the application"
        opened(page, "/deployments")
        search = shown(page.get_by_role("searchbox", name="Search deployments"), "the team deployments search")
        search.fill(application)
        link = page.locator(f'a[href$="/deployment/{deployment}"]')
        shown(link, "the deployment listed by the API")
        bench.step = "Search for a name with no deployment and clear the filter"
        search.fill(name())
        shown(page.get_by_text("No deployments found", exact=True), "the empty search result")
        search.fill("")
        shown(link, "the deployment after clearing the filter").click()
        page.wait_for_url("**" + path + "/deployment/" + deployment, timeout=12000)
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
            wait(lambda: not dialog.is_visible(), "the volume form to save", 12)
            bench.step = "Find the saved mount and change the destination"
            storage = next((row for row in bench.api("GET", route + "/storages")["persistent_storages"]
                            if row.get("name") == volume and row.get("mount_path") == "/fixture"), None)
            check(storage and storage.get("is_external"), "The existing mount is missing from the API")
            destination = page.locator(f'input[id="forms.{storage["id"]}.mountPath"]')
            shown(destination, "the volume destination").fill("/moved")
            button(page, "Save changes").click()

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
    finally:
        docker("volume", "rm", volume)
