"""Check dashboard lists and details during longer workflows."""
import json
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from ..bench import BASE, CheckFailed, check, name, wait
from .test_image_reports import quoted, row_id, sql
from .test_page_forms import field, save, settle, shown
from .test_page_lists_errors import button, opened, project_resources


@contextmanager
def deployments(route, path, label, statuses, logs=None):
    app_id = row_id("applications", route.split("/")[-1])
    ids = [name() for _ in statuses]
    now = datetime.now(timezone.utc)
    records = []
    for index, (uuid, status) in enumerate(zip(ids, statuses)):
        created = quoted((now - timedelta(minutes=len(ids) - index)).strftime("%Y-%m-%d %H:%M:%S"))
        title = label if status is not None else name()
        output = "NULL" if logs is None else quoted(json.dumps(logs))
        records.append(f"({quoted(str(app_id))},{quoted(uuid)},{quoted(title)},"
                       f"{quoted(path + '/deployment/' + uuid)},{quoted(status or 'finished')},"
                       f"{created},{created},{output})")
    sql("INSERT INTO application_deployment_queues "
        "(application_id,deployment_uuid,application_name,deployment_url,status,created_at,finished_at,logs) VALUES "
        + ",".join(records))
    try:
        yield ids
    finally:
        sql("DELETE FROM application_deployment_queues WHERE deployment_uuid IN (" +
            ",".join(quoted(uuid) for uuid in ids) + ")")


def test_PRFP_83(bench, page):
    """Keep deployment results in order when resizing, filtering and paging through a long list."""
    with project_resources(bench) as (_, app):
        label = name()
        route, path = app(label)
        statuses = ["finished" if i % 3 == 0 else "failed" for i in range(43)]
        with deployments(route, path, label, [*statuses, None]) as ids:
            opened(page, "/deployments")
            size = button(page, "Items per page")
            size.click()
            shown(page.get_by_role("option", name="25", exact=True), "a 25-row page").click()
            table = page.locator("a.dashboard-deployment-table-grid").filter(visible=True)

            def visible_ids():
                hrefs = table.evaluate_all("(links) => links.map(link => link.getAttribute('href'))")
                return [urlsplit(href).path.rsplit("/", 1)[-1] for href in hrefs]

            wait(lambda: ids[-1] in visible_ids() and len(visible_ids()) == 25,
                 "the expanded list with the unrelated deployment before searching", 20)
            bench.step = "Search the expanded list and open its second page"
            page.get_by_role("searchbox", name="Search deployments").fill(label)
            newest = list(reversed(ids[:-1]))
            wait(lambda: visible_ids() == newest[:25], "the first 25 deployments for this application", 25)
            button(page, "Next page").click()
            wait(lambda: visible_ids() == newest[25:], "the remaining deployments", 20)
            bench.step = "Filter failed deployments from page two and check both filtered pages"
            button(page, "All statuses").click()
            shown(page.get_by_role("option", name="Failed", exact=True), "the Failed filter").click()
            failed = [uuid for uuid, status in reversed(list(zip(ids, statuses))) if status == "failed"]
            wait(lambda: visible_ids() == failed[:25], "the first filtered page after resetting to page one", 20)
            button(page, "Next page").click()
            wait(lambda: visible_ids() == failed[25:], "the remaining failed deployments without repeated rows", 20)


@contextmanager
def long_log(bench, page):
    with project_resources(bench) as (_, app):
        label = name()
        route, path = app(label)
        stamp = datetime.now(timezone.utc).isoformat()
        count = 1100
        logs = [{"command": None, "output": f"fixture-line-{index:04d}",
                 "type": "stdout", "timestamp": stamp, "hidden": False, "batch": 1, "order": index}
                for index in range(1, count + 1)]
        logs.insert(551, {"command": None, "output": "fixture-hidden-debug", "type": "stdout",
                          "timestamp": stamp, "hidden": True, "batch": 1, "order": 552})
        for index, row in enumerate(logs, 1):
            row["order"] = index
        with deployments(route, path, label, ["finished"], logs) as (uuid,):
            bench.step = "Open the deployment with the seeded long log"
            opened(page, path + "/deployment/" + uuid)
            shown(page.locator("#logsContainer"), "the deployment log viewport")
            yield


def log_search(page, value):
    page.get_by_role("searchbox", name="Find in logs").fill(value)
    shown(page.locator("#logsContainer [data-log-line]").filter(has_text=value, visible=True),
          "the matching deployment log line")
    wait(lambda: page.locator("#logsContainer [data-log-line]").filter(visible=True).count() == 1,
         "only the matching log line", 20)


def log_menu(page, title):
    button(page, "Export").click()
    return shown(page.get_by_role("menuitem", name=title, exact=True).filter(visible=True), "the log export action")


def test_PRFP_84(bench, page):
    """Copy and download only the search result from a long deployment log."""
    with long_log(bench, page):
        marker = "fixture-line-0003"
        bench.step = "Search near the beginning of the long log"
        log_search(page, marker)
        page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=BASE)
        try:
            page.evaluate("navigator.clipboard.writeText('')")
            bench.step = "Copy the matching log line"
            log_menu(page, "Copy visible logs").click()
            copied = wait(lambda: page.evaluate("navigator.clipboard.readText()"), "the clipboard export", 15)
            check(marker in copied and "fixture-line-1100" not in copied, "Copy did not match the filtered log")
            bench.step = "Download the same filtered view"
            with page.expect_download(timeout=20000) as pending:
                log_menu(page, "Download visible logs").click()
            download = pending.value
            try:
                text = download.path().read_text()
                check(text.rstrip("\n") == copied.rstrip("\n"), "The download and clipboard contain different log lines")
            finally:
                download.delete()
        finally:
            page.evaluate("navigator.clipboard.writeText('')")
            page.context.clear_permissions()


def test_PRFP_85(bench, page):
    """Download the full deployment log during a search and reach the end after clearing the search."""
    with long_log(bench, page):
        log_search(page, "fixture-line-0003")
        bench.step = "Download the full log while only one matching line is visible"
        with page.expect_download(timeout=20000) as pending:
            log_menu(page, "Download full log (with debug)").click()
        download = pending.value
        try:
            text = download.path().read_text()
            check(all(marker in text for marker in ("fixture-line-0001", "fixture-hidden-debug", "fixture-line-1100")),
                  "The full export omitted a log boundary or the debug line")
        finally:
            download.delete()
        bench.step = "Clear the search and scroll the viewport to the last line"
        page.get_by_role("searchbox", name="Find in logs").fill("")
        viewport = page.locator("#logsContainer")
        shown(viewport.get_by_text("fixture-line-1100", exact=True).filter(visible=True), "the last rendered line")
        viewport.press("End")
        wait(lambda: viewport.evaluate("(el) => el.scrollHeight - el.clientHeight - el.scrollTop < 5"),
             "the log viewport to reach the end", 10)


def choose(section, page, label, value):
    button(section, label).click()
    shown(page.get_by_role("option", name=value, exact=True), "the move destination option").click()


def test_PRFP_86(bench, page):
    """Refresh an open environment page after moving its application from a second tab."""
    target_label, target_env_label = name(), name()
    target = bench.api("POST", "projects", 201, {"name": target_label})["uuid"]
    try:
        target_env = bench.api("POST", f"projects/{target}/environments", 201, {"name": target_env_label})["uuid"]
        with project_resources(bench) as (base, app):
            label = name()
            route, path = app(label)
            uuid = route.split("/")[-1]
            opened(page, base)
            listed = page.get_by_role("link", name=label, exact=True).filter(visible=True)
            shown(listed, "the application in the source environment")
            second = page.context.new_page()
            try:
                bench.step = "Move the application in a second browser tab"
                opened(second, path + "/resource-operations")
                section = second.locator("#move-resource-section")
                choose(section, second, re.compile(r"Choose a project|^Project$", re.I), target_label)
                choose(section, second, re.compile(r"Choose an environment|^Environment$", re.I), target_env_label)
                button(section, "Move resource").click()
                target_path = f"/project/{target}/environment/{target_env}"
                wait(lambda: any(row["uuid"] == uuid for row in
                                bench.api("GET", f"projects/{target}/{target_env}").get("applications") or []),
                     "the application in the destination API", 30)
                bench.step = "Reload the source list and open the destination list"
                page.reload()
                settle(page)
                listed.wait_for(state="hidden", timeout=15000)
                opened(page, target_path)
                shown(page.get_by_role("link", name=label, exact=True).filter(visible=True),
                      "the moved application in the destination dashboard")
            finally:
                second.close()
    finally:
        bench.api("DELETE", "projects/" + target)
        bench.api("GET", "projects/" + target, 404)


def test_PRFP_87(bench, page):
    """Update the application heading and browser title immediately after a rename."""
    with project_resources(bench) as (_, app):
        before, after = "old-" + name()[-5:], "new-" + name()[-5:]
        route, path = app(before)
        opened(page, path)
        wait(lambda: before in page.title(), "the original application browser title", 12)
        bench.step = "Rename the application while the configuration page stays open"
        field(page, "Name").fill(after)
        save(bench, page)
        wait(lambda: bench.api("GET", route)["name"] == after, "the new application name in the API", 20)
        settle(page)
        bench.step = "Check the breadcrumb and browser title before a full reload"
        breadcrumb = page.locator("[data-page-context]").get_by_text(after, exact=True).filter(visible=True)
        try:
            wait(lambda: breadcrumb.count() and after in page.title() and before not in page.title(),
                 "the new application name in navigation and browser title", 12)
        except CheckFailed:
            raise CheckFailed(f"The name was saved. New name in the breadcrumb: {bool(breadcrumb.count())}. "
                              f"New name in the browser title: {after in page.title()}.") from None
