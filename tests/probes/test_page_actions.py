"""Verify dashboard actions against the API, Docker, and persisted browser state."""
import os
import re

from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import CheckFailed, check, docker, name, open_screen, wait
from ..deployment import containers, create, encoded, queue
from ..running import host, inspect

NGINX = "nginx:1.29.4-alpine"
POSTGRES = "postgres:15.15-alpine"
TIMEOUT = 60_000


def _show(locator, failure):
    try:
        locator.first.wait_for(state="visible", timeout=TIMEOUT)
    except BrowserTimeout:
        raise CheckFailed(failure) from None
    return locator.first


def _button(scope, label):
    return scope.get_by_role("button", name=label, exact=isinstance(label, str))


def _click(scope, label, failure):
    _show(_button(scope, label), failure).click()


def _open(bench, page, path):
    bench.step = "Open the resource dashboard"
    open_screen(page, path)


def _environment(bench):
    server = host(bench)
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]
    return project, env["uuid"], server


def _image(bench, project, env, server, label=None):
    bench.step = "Create a stopped application for the dashboard action"
    return bench.api("POST", "applications/dockerimage", 201, dict(
        name=label or name(), project_uuid=project, environment_uuid=env, server_uuid=server,
        docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine",
        ports_exposes="80", autogenerate_domain=False))["uuid"]


def _app(bench):
    project, env, server = _environment(bench)
    app = _image(bench, project, env, server)
    return app, _page_path(project, env, "application", app)


def _page_path(project, env, kind, uuid):
    return f"/project/{project}/environment/{env}/{kind}/{uuid}"


def _terminal(bench, deployment, expected="finished"):
    bench.step = "Verify the deployment reached its terminal state in the API"

    def ended():
        status = bench.api("GET", f"deployments/{deployment}")["status"]
        if status in ("queued", "in_progress", "pending"):
            return False
        check(status == expected, "The deployment reached the wrong terminal state")
        return True

    wait(ended, "the expected deployment state in the API", 150)


def _running_app(bench, app, previous=None):
    bench.step = "Verify the current application container in Docker"

    def active():
        rows = [inspect(item) for item in containers(app)]
        return next((row for row in rows if row and row["State"]["Running"] and row["Id"] != previous), None)

    return wait(active, "a running container for the selected application", 90)


def _start_app(bench, app):
    _terminal(bench, queue(bench, app))
    return _running_app(bench, app)


def _badge(page, state):
    pattern = r"^Running\b" if state == "running" else r"^(?:Stopped|Exited)\b"
    _show(page.locator('button[aria-haspopup="menu"]').filter(has_text=re.compile(pattern, re.I)),
          f"The status badge did not change to {state}")


def _mark_document(page):
    page.evaluate("window.__actionProbeDocument = true")


def _same_document(page):
    check(page.evaluate("window.__actionProbeDocument === true"), "The dashboard reloaded the document")


def _visible_dialog(page):
    return page.get_by_role("dialog").filter(visible=True).last


def _confirm_action(page):
    modal = _show(_visible_dialog(page), "The action confirmation dialog did not open")
    final = _button(modal, re.compile(r"^(Confirm|Stop Application|Restart Application|Stop Database|Restart Service Container)$", re.I))
    if not final.first.is_visible() and _button(modal, "Continue").first.is_visible():
        _click(modal, "Continue", "The action dialog has no continue button")
    _show(final, "The action dialog has no final confirmation button").click()


def _deployment_on_page(bench, page):
    bench.step = "Wait for the deployment log page to open"
    try:
        page.wait_for_url(re.compile(r"/deployment/[^/?#]+"), timeout=TIMEOUT)
    except BrowserTimeout:
        raise CheckFailed("The deploy button did not open a deployment log") from None
    return page.url.split("/deployment/", 1)[1].split("?", 1)[0].split("#", 1)[0]


def _app_menu(page, action):
    actions = page.locator("#application-desktop-actions, #application-mobile-actions").filter(visible=True)
    _click(actions, re.compile(r"^(More actions|Deployment actions)$", re.I), "The application action menu did not open")
    _show(page.get_by_role("menuitem", name=action, exact=True),
          "The application action menu is missing the requested action").click()


def test_PRAC_01(bench, page):
    """Deploy from the dashboard and finish the log in the same browser document."""
    host(bench)
    _, app, path, _ = create(bench, dockerfile=f"FROM {NGINX}\nRUN sleep 20\nEXPOSE 80\n")
    _open(bench, page, path)
    bench.step = "Click Deploy on the stopped application"
    _badge(page, "stopped")
    _click(page, "Deploy", "The stopped application has no Deploy button")
    deployment = _deployment_on_page(bench, page)
    bench.step = "Mark the open deployment log before it finishes"
    _show(page.locator("#logsContainer"), "The deployment log viewer did not appear")
    check(bench.api("GET", f"deployments/{deployment}")["status"] in ("queued", "in_progress", "pending"),
          "The fixture deployment finished before the live log could be observed")
    _mark_document(page)
    _terminal(bench, deployment)
    bench.step = "Verify the log shows Finished without a browser reload"
    _show(page.get_by_text("Finished", exact=True), "The deployment log never showed Finished")
    _same_document(page)
    _running_app(bench, app)
    bench.step = "Verify the application badge becomes running in the deployment document"
    _badge(page, "running")
    _same_document(page)


def test_PRAC_02(bench, page):
    """Restart only the selected app and show its stopped status without a reload."""
    project, env, server = _environment(bench)
    app = _image(bench, project, env, server)
    sibling = _image(bench, project, env, server)
    initial = _start_app(bench, app)
    other = _start_app(bench, sibling)
    path = _page_path(project, env, "application", app)
    _open(bench, page, path)
    bench.step = "Restart the selected running application"
    _badge(page, "running")
    _app_menu(page, "Restart")
    _confirm_action(page)
    replacement = _running_app(bench, app, previous=initial["Id"])
    bench.step = "Return to the application and open its Stop action"
    _open(bench, page, path)
    _badge(page, "running")
    _mark_document(page)
    _app_menu(page, "Stop")
    _confirm_action(page)
    bench.step = "Verify the selected container stopped and the other app still runs"
    wait(lambda: not containers(app), "the selected application to stop in Docker", 90)
    old = inspect(replacement["Id"])
    check(old is None or not old["State"]["Running"], "The selected container is still running")
    untouched = inspect(other["Id"])
    check(untouched and untouched["State"]["Running"] and untouched["State"]["StartedAt"] == other["State"]["StartedAt"],
          "The action also restarted or stopped the other application")
    bench.step = "Verify the stopped badge updates in the same document"
    _badge(page, "stopped")
    _same_document(page)


def test_PRAC_03(bench, page):
    """Read a Docker log marker, find it, and reload only the last log line."""
    app, path = _app(bench)
    row = _start_app(bench, app)
    marker = name()
    tail = name()
    bench.step = "Write two lines to the running container log and verify Docker can read them"
    docker("exec", row["Id"], "sh", "-ec",
           'printf "%s\\n%s\\n" "$1" "$2" > /proc/1/fd/1', "fixture", marker, tail)
    wait(lambda: marker in docker("logs", "--tail", "2", row["Id"], logs=True), "the marker in the Docker log", 45)
    _open(bench, page, path + "/logs")
    bench.step = "Find the marker in the runtime log viewer"
    _show(page.get_by_text(marker, exact=True), "The runtime log did not show the Docker marker")
    search = _show(page.get_by_role("searchbox", name="Find in logs"), "The runtime log has no search box")
    search.fill(marker)
    _show(page.locator(".log-highlight").filter(has_text=marker), "Searching the runtime log did not highlight the marker")
    search.fill("")
    bench.step = "Set the viewer to one line and check the response"
    lines = _show(page.locator(".logs-viewer-lines-input"), "The runtime log has no line count control")
    lines.fill("1")
    lines.press("Enter")
    _show(page.get_by_text(tail, exact=True), "The runtime log did not show the final Docker line")
    try:
        page.get_by_text(marker, exact=True).first.wait_for(state="hidden", timeout=TIMEOUT)
    except BrowserTimeout:
        raise CheckFailed("The runtime log kept old lines after setting the count to one") from None


def test_PRAC_04(bench, page):
    """Cancel an active build from its log and keep it from starting a container."""
    host(bench)
    _, app, path, _ = create(bench, dockerfile=f"FROM {NGINX}\nRUN sleep 90\nEXPOSE 80\n")
    deployment = queue(bench, app)
    bench.step = "Wait until the build is in progress"
    wait(lambda: bench.api("GET", f"deployments/{deployment}")["status"] == "in_progress",
         "the build to start", 90)
    _open(bench, page, f"{path}/deployment/{deployment}")
    bench.step = "Cancel the active deployment in the browser"
    _show(page.locator(".logs-viewer-cancel-btn"), "The running deployment has no Cancel button").click()
    _terminal(bench, deployment, "cancelled-by-user")
    bench.step = "Verify Docker has no running app container from the cancelled deployment"
    check(not containers(app), "The cancelled build started the application container")


def test_PRAC_05(bench, page):
    """Restart one service container without restarting its sibling."""
    project, env, server = _environment(bench)
    bench.step = "Create and start a service with two application containers"
    compose = f"services:\n  web:\n    image: {NGINX}\n  other:\n    image: {NGINX}\n"
    service = bench.api("POST", "services", 201, dict(project_uuid=project, environment_uuid=env,
                        server_uuid=server, name=name(), docker_compose_raw=encoded(compose)))["uuid"]
    bench.api("POST", f"services/{service}/start", 200, {})
    part = f"web-{service}"
    sibling = f"other-{service}"
    bench.step = "Verify both service parts are running"
    for container in (part, sibling):
        wait(lambda: (row := inspect(container)) and row["State"]["Running"], "the service part to run", 90)
    initial, other = inspect(part), inspect(sibling)
    _open(bench, page, _page_path(project, env, "service", service))
    bench.step = "Restart only the web part from its resource card"
    card = page.locator(".group").filter(has=page.get_by_text(re.compile(r"^web$", re.I))).filter(
        has=_button(page, "Restart")).filter(visible=True).last
    _click(card, "Restart", "The web service card has no Restart button")
    _confirm_action(page)
    wait(lambda: (row := inspect(part)) and row["State"]["Running"]
         and row["State"]["StartedAt"] != initial["State"]["StartedAt"], "the selected service part to restart", 90)
    bench.step = "Verify the sibling container kept running"
    untouched = inspect(sibling)
    check(untouched and untouched["Id"] == other["Id"] and untouched["State"]["Running"]
          and untouched["State"]["StartedAt"] == other["State"]["StartedAt"],
          "Restarting one service part changed its sibling")


def test_PRAC_06(bench, page):
    """Start PostgreSQL, unlock the import dialog, and run a local backup from the dashboard."""
    project, env, server = _environment(bench)
    bench.step = "Create a stopped PostgreSQL database and a disabled scheduled backup"
    uuid = bench.api("POST", "databases/postgresql", 201, dict(project_uuid=project, environment_uuid=env,
                     server_uuid=server, name=name(), image=POSTGRES))["uuid"]
    api = f"databases/{uuid}"
    schedule = bench.api("POST", api + "/backups", 201,
                         dict(frequency="0 0 * * *", enabled=False, save_s3=False))["uuid"]
    path = _page_path(project, env, "database", uuid) + "/backups"
    _open(bench, page, path)
    bench.step = "Open the import dialog before starting the database"
    _click(page, "Import backup", "The backup page has no import action")
    modal = _show(_visible_dialog(page), "The import dialog did not open")
    _show(modal.get_by_text(re.compile(r"start the database|database.*running", re.I)),
          "The import dialog did not explain the stopped database")
    page.keyboard.press("Escape")
    bench.step = "Start PostgreSQL using its dashboard button"
    _mark_document(page)
    _click(page, "Start", "The stopped database has no Start button")
    wait(lambda: bench.api("GET", api)["status"].startswith("running"), "the database API to report running", 150)
    bench.step = "Verify the database badge changes without a browser reload"
    _badge(page, "running")
    _same_document(page)
    page.keyboard.press("Escape")
    bench.step = "Reopen the import dialog and check that a backup can be selected"
    _click(page, "Import backup", "The running database has no import action")
    modal = _show(_visible_dialog(page), "The running database import dialog did not open")
    _show(modal.get_by_text(re.compile(r"upload|backup source|from.*server", re.I)),
          "The running database did not offer an import source")
    page.keyboard.press("Escape")
    bench.step = "Run the saved local schedule using Back up now"
    _click(page, "Backup schedule actions", "The backup schedule has no action menu")
    _show(page.get_by_role("menuitem", name=re.compile(r"^Back up now$", re.I)),
          "The running database has no Back up now action").click()

    def executed():
        rows = bench.api("GET", f"{api}/backups/{schedule}/executions")
        if isinstance(rows, dict):
            rows = rows["executions"]
        return next((row for row in rows or [] if row["status"] == "success"), None)

    wait(executed, "a successful backup execution of the selected schedule", 90)


def _named(rows, label):
    return next((row for row in rows if row["name"] == label), None)


def _environment_api(project, env):
    return f"projects/{project}/{env}"


def _form_submit(modal, failure):
    _show(modal.locator('button[type="submit"]'), failure).click()


def _choice(page, section, label, value):
    _click(section, label, "The destination selector did not open")
    _show(page.get_by_role("option", name=value, exact=True),
          "The destination selector did not list the requested item").click()


def test_PRAC_07(bench, page):
    """Create a project, environment and Docker image application through dashboard forms."""
    host(bench)
    project_name, environment_name = name(), name()
    _open(bench, page, "/projects")
    bench.step = "Create a project through its New project dialog"
    _click(page, re.compile(r"^New project$", re.I), "The projects page has no New project button")
    modal = _show(_visible_dialog(page), "The New project dialog did not open")
    modal.get_by_label("Name", exact=True).fill(project_name)
    _form_submit(modal, "The project dialog has no submit button")
    project = wait(lambda: _named(bench.api("GET", "projects"), project_name), "the created project in the API", 60)["uuid"]
    _open(bench, page, f"/project/{project}")
    bench.step = "Create an environment through its New environment dialog"
    _click(page, re.compile(r"^New environment$", re.I), "The project page has no New environment button")
    modal = _show(_visible_dialog(page), "The New environment dialog did not open")
    modal.get_by_label("Name", exact=True).fill(environment_name)
    _form_submit(modal, "The environment dialog has no submit button")
    env = wait(lambda: _named(bench.api("GET", f"projects/{project}/environments"), environment_name),
               "the created environment in the API", 60)["uuid"]
    _open(bench, page, f"/project/{project}/environment/{env}")
    bench.step = "Open the resource picker and choose Docker image"
    create_link = page.get_by_role("link", name=re.compile(r"^(?:\+\s*)?(New|Add|Create) resource$", re.I))
    _show(create_link, "The environment has no New resource link").click()
    choice = page.get_by_role("link", name=re.compile(r"^Docker image\b", re.I)).or_(
        _button(page, re.compile(r"^Docker image\b", re.I)))
    _show(choice, "The resource picker has no Docker image option").click()
    bench.step = "Submit the pinned image reference and check which environment owns it"
    _show(page.get_by_label("Image name", exact=True), "The image application form did not open").fill(NGINX)
    _click(page, re.compile(r"^Create application$", re.I), "The Docker image form has no Create application button")
    app_row = wait(lambda: next(iter(bench.api("GET", _environment_api(project, env)).get("applications") or []), None),
                   "the new application in the selected environment", 60)
    settings = bench.api("GET", f"applications/{app_row['uuid']}")
    check(settings.get("docker_registry_image_name") == "nginx"
          and settings.get("docker_registry_image_tag") == "1.29.4-alpine",
          "The saved application did not preserve the image and tag")


def test_PRAC_08(bench, page):
    """Clone an environment and verify the copy has its own resource UUID."""
    project, env, server = _environment(bench)
    app = _image(bench, project, env, server)
    label = name()
    _open(bench, page, f"/project/{project}/environment/{env}/clone")
    bench.step = "Choose localhost and clone the environment from its form"
    _show(page.get_by_label("New name", exact=True), "The clone form is missing its name input").fill(label)
    destination = page.locator("button.clone-destinations-table-grid").filter(has_text="localhost")
    _show(destination, "The clone form did not offer localhost").click()
    _click(page, "Clone to environment", "The clone form has no Clone to environment button")
    clone = wait(lambda: _named(bench.api("GET", f"projects/{project}/environments"), label),
                 "the cloned environment in the project API", 90)
    bench.step = "Compare the original and copied application records"
    copied = wait(lambda: bench.api("GET", _environment_api(project, clone["uuid"])).get("applications"),
                  "the copied application in the new environment", 90)
    check(len(copied) == 1 and copied[0]["uuid"] != app, "The environment did not receive an independent application copy")
    original = bench.api("GET", _environment_api(project, env))["applications"]
    check(any(row["uuid"] == app for row in original), "Cloning removed the original application")
    check(bench.api("GET", f"applications/{copied[0]['uuid']}").get("docker_registry_image_tag") == "1.29.4-alpine",
          "The copied application did not preserve its image tag")


def test_PRAC_09(bench, page):
    """Move a running application to another environment without replacing its container."""
    project, env, server = _environment(bench)
    app = _image(bench, project, env, server)
    initial = _start_app(bench, app)
    target_project, target_name = name(), name()
    bench.step = "Create a separate destination project and environment"
    target = bench.api("POST", "projects", 201, {"name": target_project})["uuid"]
    destination = bench.api("POST", f"projects/{target}/environments", 201, {"name": target_name})["uuid"]
    _open(bench, page, _page_path(project, env, "application", app) + "/resource-operations")
    bench.step = "Select the destination project and environment in the Move form"
    section = page.locator("#move-resource-section")
    _choice(page, section, re.compile(r"Choose a project|^Project$", re.I), target_project)
    _choice(page, section, re.compile(r"Choose an environment|^Environment$", re.I), target_name)
    _click(section, "Move resource", "The move form did not enable the Move resource button")
    bench.step = "Verify the destination owns the same application UUID"
    wait(lambda: any(row["uuid"] == app for row in bench.api(
        "GET", _environment_api(target, destination)).get("applications") or []),
        "the moved application in the destination environment", 60)
    old = bench.api("GET", _environment_api(project, env)).get("applications") or []
    check(all(row["uuid"] != app for row in old), "The moved application still appears in the source environment")
    row = inspect(initial["Id"])
    check(row and row["State"]["Running"] and row["State"]["StartedAt"] == initial["State"]["StartedAt"],
          "Moving the application changed its running container")


def test_PRAC_10(bench, page):
    """Assign a new application tag, remove the assignment and delete the team tag."""
    app, path = _app(bench)
    label = name()
    _open(bench, page, path + "/tags")
    bench.step = "Add a new tag using the application tag form"
    page.get_by_label("Tag names", exact=True).fill(label)
    _click(page, "Add tags", "The tag form has no Add tags button")

    def assigned():
        reply = bench.api("GET", f"applications/{app}/tags")
        tags = (reply.get("tags") if isinstance(reply, dict) else reply) or []
        return any((tag.get("name") if isinstance(tag, dict) else tag) == label for tag in tags)

    wait(assigned, "the assigned tag in the application API", 60)
    bench.step = "Remove the tag from this application"
    item = page.locator("#assigned-tags-section").locator("div").filter(
        has=page.get_by_text(label, exact=True)).filter(has=_button(page, "Remove")).last
    _click(item, "Remove", "The assigned tag has no Remove button")
    wait(lambda: not assigned(), "removal of the tag from the application API", 60)
    _open(bench, page, f"/tags/{label}")
    bench.step = "Delete the now-unassigned tag through its confirmation dialog"
    _click(page, "Delete", "The tag page has no Delete button")
    modal = _show(_visible_dialog(page), "The tag deletion dialog did not open")
    _show(modal.get_by_label("Tag Name", exact=True), "The tag deletion dialog has no name field").fill(label)
    _click(modal, re.compile(r"^Delete tag$", re.I), "The tag dialog has no final Delete tag button")
    wait(lambda: not _named(bench.api("GET", "tags"), label), "removal of the team tag from the API", 60)


def test_PRAC_11(bench, page):
    """Keep resource deletion disabled for incorrect confirmation text and delete after confirmation."""
    app, path = _app(bench)
    label = bench.api("GET", f"applications/{app}")["name"]
    _open(bench, page, path + "/danger")
    bench.step = "Open the application deletion confirmation"
    _click(page, re.compile(r"^Delete application$", re.I), "The danger page has no Delete application button")
    modal = _show(_visible_dialog(page), "The deletion confirmation did not open")
    fields = modal.locator('input[type="text"]:not([readonly])').filter(visible=True)
    if not fields.first.is_visible() and _button(modal, "Continue").first.is_visible():
        _click(modal, "Continue", "The deletion dialog did not advance to confirmation text")
    text = _show(fields, "The deletion dialog has no confirmation text field")
    next_step = _show(_button(modal, re.compile(r"^(Continue|Confirm|Permanently Delete)$", re.I)),
                      "The deletion dialog has no confirmation button")
    bench.step = "Enter the wrong text and verify deletion stays disabled"
    text.fill("incorrect-resource-name")
    check(next_step.is_disabled(), "The deletion dialog accepted incorrect confirmation text")
    bench.api("GET", f"applications/{app}")
    bench.step = "Enter the correct name and complete the deletion confirmation"
    text.fill(label)
    next_step.click()
    password = modal.locator('input[type="password"]').filter(visible=True)
    if password.count():
        password.first.fill(os.environ["BENCH_PASSWORD"])
        _click(modal, re.compile(r"^(Confirm|Permanently Delete|Delete application)$", re.I),
               "The password confirmation has no final Delete button")
    bench.step = "Verify the application no longer exists in the API"
    wait(lambda: bench.http.get(f"applications/{app}").status_code == 404, "application deletion in the API", 90)


def test_PRAC_12(bench, page):
    """Find a newly created resource and persist a canvas card move after reload."""
    project, env, server = _environment(bench)
    _open(bench, page, f"/project/{project}/environment/{env}")
    label = name()
    app = _image(bench, project, env, server, label=label)
    bench.step = "Find the newly created application using global search"
    page.keyboard.press("Control+k")
    search = _show(page.get_by_role("dialog", name="Search"), "The global search shortcut did not open the palette")
    _show(search.get_by_placeholder(re.compile(r"Search resources", re.I)),
          "The global search palette has no resource search field").fill(label)
    _show(search.get_by_text(label, exact=True), "Global search did not return the new application").click()
    try:
        page.wait_for_url(re.compile(rf"/application/{re.escape(app)}(?:$|[/?#])"), timeout=TIMEOUT)
    except BrowserTimeout:
        raise CheckFailed("The search result did not open the matching application") from None
    canvas = f"/project/{project}/environment/{env}/canvas"
    api = f"/canvas/api/projects/{project}/environments/{env}/canvas"
    _open(bench, page, canvas)
    bench.step = "Compare the new application's canvas card with the canvas API"

    def canvas_data():
        reply = page.request.get(api, timeout=15_000)
        check(reply.status == 200, f"The canvas API returned HTTP {reply.status}")
        return reply.json()

    payload = canvas_data()
    check(any(node["id"] == app for node in payload["nodes"]), "The new application is missing from the canvas API")
    previous = (payload.get("positions") or {}).get(app)
    card = _show(page.locator("[data-ec-card]").filter(has_text=label), "The new application has no canvas card")
    bench.step = "Drag the card and wait for the new coordinates to be saved"
    card.scroll_into_view_if_needed()
    box = card.bounding_box()
    check(box is not None, "The canvas card could not be positioned for dragging")
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x + 135, y + 85, steps=12)
    page.mouse.up()

    def saved():
        position = (canvas_data().get("positions") or {}).get(app)
        return position if position and position != previous else None

    position = wait(saved, "the dragged coordinates in the canvas API", 60)
    bench.step = "Reload the canvas and compare the rendered card with the saved coordinates"
    page.reload()
    card = _show(page.locator("[data-ec-card]").filter(has_text=label), "The moved card is missing after reload")
    actual = card.evaluate("(card) => [parseFloat(card.style.left), parseFloat(card.style.top)]")
    check(all(isinstance(value, (int, float)) and abs(value - position[axis]) <= 1
              for value, axis in zip(actual, ("x", "y"), strict=True)),
          "The canvas card did not return to its saved coordinates")
