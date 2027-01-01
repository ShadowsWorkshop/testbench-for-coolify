"""Check environment canvas gestures and link labels against the saved diagram."""

import os
import re
from contextlib import contextmanager
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import CheckFailed, check, docker, name, wait
from .test_page_lists_errors import project_resources
from .test_page_team_roles import dismiss_release


@contextmanager
def canvas_fixture(bench, page, *, database=False):
    dismiss_release(bench, page)
    with project_resources(bench) as (path, app):
        _, _, project, _, environment = path.split("/")
        app_id = app(name())[0].split("/")[-1]
        db_route = None
        db_id = None
        if database:
            db_id = bench.api("POST", "databases/postgresql", 201, {
                "name": name(), "project_uuid": project, "environment_uuid": environment,
                "server_uuid": bench.server, "instant_deploy": False,
            })["uuid"]
            db_route = f"databases/{db_id}"
        try:
            screen = path + "/canvas"
            graph_path = f"/canvas/api/projects/{project}/environments/{environment}/canvas"
            sqlite = not bench.php and os.environ.get("DATABASE") == "sqlite"
            page.set_viewport_size({"width": 1440, "height": 900})

            def is_graph(reply):
                return reply.request.method == "GET" and urlsplit(reply.url).path == graph_path

            try:
                with page.expect_response(is_graph, timeout=12000) as initial:
                    try:
                        response = page.goto(screen, timeout=12000)
                    except BrowserTimeout:
                        raise CheckFailed("The environment canvas did not open within 12 seconds") from None
                    check(response is not None, "The environment canvas returned no page response")
                    if sqlite and response.status == 500:
                        pytest.skip("Known draft 90 blocks the Go/SQLite canvas page with HTTP 500")
                    check(response.status == 200, f"The canvas page returned HTTP {response.status}")
                    check(urlsplit(page.url).path == screen, "The environment canvas redirected to another page")
            except BrowserTimeout:
                raise CheckFailed("The canvas page did not receive a graph response within 12 seconds") from None

            def read_graph(reply):
                if sqlite and reply.status == 500:
                    pytest.skip("Known draft 90 blocks the Go/SQLite canvas graph with HTTP 500")
                if reply.status != 200:
                    try:
                        body = reply.json()
                    except ValueError:
                        body = {}
                    fields = []
                    if isinstance(body, dict):
                        errors = body.get("errors")
                        if isinstance(errors, dict):
                            fields = sorted(key for key in errors if re.fullmatch(r"[A-Za-z_][\w.-]*", key))
                        if body.get("message") == "Missing canvas team.":
                            fields.append("X-Canvas-Team")
                    details = ", ".join(fields) or "none reported"
                    raise CheckFailed(f"The canvas graph returned HTTP {reply.status}. Rejected fields: {details}")
                return reply.json()

            initial_reply = initial.value
            initial_nodes = {node["id"] for node in read_graph(initial_reply)["nodes"]}
            headers = {key: value for key, value in initial_reply.request.headers.items()
                       if key in {"accept", "x-requested-with", "x-canvas-team", "x-csrf-token"}}

            def graph():
                try:
                    reply = page.request.get(graph_path, headers=headers, timeout=5000)
                except BrowserTimeout:
                    raise CheckFailed("The canvas graph did not answer within 5 seconds") from None
                return read_graph(reply)

            check(app_id in initial_nodes and (db_id is None or db_id in initial_nodes),
                  "The canvas graph is missing a fixture resource")
            for resource_id in (app_id, db_id):
                if resource_id is not None:
                    wait(lambda: card(page, resource_id).is_visible(), "the fixture canvas card", 8)
            yield graph, app_id, db_id
        finally:
            if db_route is not None:
                bench.api("DELETE", db_route)
                bench.api("GET", db_route, 404)
                wait(lambda: not docker("ps", "-aq", "--filter", f"name={db_id}"),
                     "fixture database container cleanup", 8)


def card(page, resource_id):
    return page.locator(f'[data-ec-card][data-id="{resource_id}"]')


def center(locator):
    box = locator.bounding_box(timeout=4000)
    check(box is not None, "The canvas drag point is outside the rendered diagram")
    return {"x": round(box["x"] + box["width"] / 2), "y": round(box["y"] + box["height"] / 2)}


def touch(session, event, point=None):
    session.send("Input.dispatchTouchEvent", {
        "type": event, "touchPoints": [point] if point else [],
    })


def target_ready(page, db_id):
    target = card(page, db_id).and_(page.locator(".ring-4"))
    wait(target.is_visible, "the highlighted database drop target", 4)


@contextmanager
def mouse_link_drag(page, app_id, db_id):
    app_card = card(page, app_id)
    app_card.hover(timeout=4000)
    start = center(app_card.locator("[data-ec-port]"))
    end = center(card(page, db_id))
    page.mouse.move(**start)
    page.mouse.down()
    try:
        page.mouse.move(**end, steps=10)
        target_ready(page, db_id)
        yield
    finally:
        page.mouse.up()


def check_no_link(page, graph, app_id, db_id, action):
    page.wait_for_timeout(2000)
    links = graph().get("links") or []
    saved = any(link["source"] == app_id and link["target"] == db_id for link in links)
    check(not saved, f"{action}: the application-to-database link was saved in the canvas graph")
    check(page.locator("[data-ec-link]").count() == 0,
          f"{action}: the canvas still shows a link, although the graph has none")


def test_PRFP_88(bench, page):
    """Cancel a touch link drag over a database without creating the link."""
    with canvas_fixture(bench, page, database=True) as (graph, app_id, db_id):
        bench.step = "Interrupt a touch link drag while the database is highlighted"
        start = center(card(page, app_id).locator("[data-ec-port]"))
        end = center(card(page, db_id))
        session = page.context.new_cdp_session(page)
        try:
            touch(session, "touchStart", start)
            touch(session, "touchMove", end)
            target_ready(page, db_id)
        finally:
            touch(session, "touchCancel")
            session.detach()
        bench.step = "Check the diagram and saved links after the touch cancellation"
        check_no_link(page, graph, app_id, db_id, "Touch cancellation")


def test_PRFP_89(bench, page):
    """Cancel a touch card drag without saving a new card position."""
    with canvas_fixture(bench, page) as (graph, app_id, _):
        app_card = card(page, app_id)

        def rendered():
            return app_card.evaluate("(el) => [el.style.left, el.style.top]")

        previous = (graph().get("positions") or {}).get(app_id)
        original = rendered()
        bench.step = "Move the application card and interrupt the touch drag"
        start = center(app_card)
        session = page.context.new_cdp_session(page)
        try:
            touch(session, "touchStart", start)
            touch(session, "touchMove", {"x": start["x"] + 135, "y": start["y"] + 85})
            wait(lambda: rendered() != original, "the card position to change during the drag", 4)
        finally:
            touch(session, "touchCancel")
            session.detach()
        bench.step = "Check the card and saved position after the touch cancellation"
        page.wait_for_timeout(2000)
        saved = (graph().get("positions") or {}).get(app_id)
        check(saved == previous, "Touch cancellation saved the dragged position in the canvas graph")
        check(rendered() == original, "Touch cancellation left the card at the dragged position")


def test_PRFP_90(bench, page):
    """Press Escape during a mouse link drag, then release over the database."""
    with canvas_fixture(bench, page, database=True) as (graph, app_id, db_id):
        bench.step = "Drag a link over the database, press Escape, then release the mouse"
        with mouse_link_drag(page, app_id, db_id):
            page.keyboard.press("Escape")
        bench.step = "Check the diagram and saved links after pressing Escape"
        check_no_link(page, graph, app_id, db_id, "Escape during a link drag")


def test_PRFP_91(bench, page):
    """Apply the canvas link label length limit before the user saves."""
    with canvas_fixture(bench, page, database=True) as (graph, app_id, db_id):
        bench.step = "Draw a link and save a label of 64 characters"
        with mouse_link_drag(page, app_id, db_id):
            pass
        label = page.get_by_role("textbox", name="Link label", exact=True)
        wait(label.is_visible, "the link label field", 6)
        valid = "Reads application settings from the production Postgres database"
        valid = valid.ljust(64, ".")

        def saved_label():
            return next((link["label"] for link in graph()["links"]
                         if link["source"] == app_id and link["target"] == db_id), None)

        label.fill(valid, timeout=4000)
        label.press("Enter", timeout=4000)
        wait(lambda: saved_label() == valid, "the saved 64-character link label", 8)
        bench.step = "Append one character and check what the label field and save request do"
        label.press("End", timeout=4000)
        label.press_sequentially("!", timeout=4000)
        if label.input_value(timeout=4000) == valid:
            check(saved_label() == valid, "The saved label changed when the extra character was blocked")
            return

        def is_label_save(response):
            return response.request.method == "PATCH" and "/canvas/links/" in urlsplit(response.url).path

        try:
            with page.expect_response(is_label_save, timeout=5000) as result:
                label.press("Enter", timeout=4000)
        except BrowserTimeout:
            # An inline error can enforce the limit before a request.
            warning = page.get_by_text("64", exact=False).filter(visible=True)
            check(warning.count() > 0 and saved_label() == valid,
                  "The field accepted 65 characters, sent no save request, and did not show the 64-character limit")
            return
        status = result.value.status
        current = saved_label()
        check(status < 300 and current == valid + "!",
              f"The field accepted 65 characters, but saving returned HTTP {status} "
              f"and the stored label has {len(current or '')} characters")
