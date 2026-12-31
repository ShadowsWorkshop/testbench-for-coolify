"""Check dashboard settings against the public API."""
import re

from playwright.sync_api import Error as BrowserError

from ..bench import CheckFailed, check, name, wait
from ..running import host, proxy
from .test_page_forms import field, shown, text, visit


def stable(row):
    return {key: value for key, value in row.items() if key not in ("updated_at", "updatedAt")}


def row_by(bench, route, key, value, part=None):
    def read():
        rows = bench.api("GET", route)
        row = next((row for row in (rows[part] if part else rows) if row[key] == value), None)
        check(row is not None, "The API row is missing")
        return stable(row)

    return read


def button(scope, title):
    return shown(scope.get_by_role("button", name=title, exact=True), "the " + title + " button")


def dialog(page, title):
    return shown(page.get_by_role("dialog", name=title, exact=True), "the " + title + " dialog")


def save_bar(page):
    button(page.locator(".is-dirty").filter(visible=True), "Save changes").click()


def project_fixture(bench):
    bench.step = "Create the project and environment"
    project = bench.project()
    route = f"projects/{project}/environments"
    return project, bench.api("GET", route)[0], route


def resource(bench, database=False):
    server = host(bench)
    project, env, _ = project_fixture(bench)
    where = dict(project_uuid=project, environment_uuid=env["uuid"], server_uuid=server, name=name())
    bench.step = "Create the stopped resource"
    if database:
        uuid = bench.api("POST", "databases/postgresql", 201, where | {"image": "postgres:15.15-alpine"})["uuid"]
        kind, route = "database", f"databases/{uuid}"
    else:
        uuid = bench.api("POST", "applications/dockerimage", 201, where | dict(
            docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine",
            ports_exposes="80", autogenerate_domain=False))["uuid"]
        kind, route = "application", f"applications/{uuid}"
    return f"/project/{project}/environment/{env['uuid']}/{kind}/{uuid}", route


def unchanged(before, after, except_keys=()):
    for key in sorted(before.keys() | after.keys()):
        if key not in except_keys:
            check(key in before and key in after and before[key] == after[key],
                  "An unedited API field changed")


def rejected(bench, page, read, before, pattern):
    bench.step = "Check the validation error and the API"
    shown(page.get_by_text(re.compile(pattern, re.I)).filter(visible=True), "the validation error")
    unchanged(before, read())


def edit(bench, page, path, read, open_field, key, valid, invalid, error, *, saved_notice=None):
    visit(bench, page, path)
    before = read()
    check(key in before, f"The API does not expose {key}")
    try:
        bench.step = "Change " + key + " and save"
        open_field().fill(valid)
        save_bar(page)
        if saved_notice:
            notice = page.get_by_role("region", name="Notifications").get_by_text(saved_notice, exact=True)
            shown(notice, "the save confirmation")
        else:
            wait(lambda: text(read().get(key)) == valid, "the saved " + key, 30)
        visit(bench, page, path)
        control = open_field()
        bench.step = "Compare " + key + " after reload"
        reloaded = control.input_value()
        after = read()
        bench.step = "Submit an invalid " + key
        control.fill(invalid)
        save_bar(page)
        rejected(bench, page, read, after, error)
        bench.step = "Compare the saved settings"
        check(text(after.get(key)) == valid, f"The API did not save {key}")
        check(reloaded == valid, f"The reloaded field {key} does not match the edit")
        unchanged(before, after, (key,))
    except BrowserError:
        raise CheckFailed(f"The browser could not edit {key}") from None


def shared_seed(bench):
    project, _, _ = project_fixture(bench)
    bench.step = "Create two project shared variables"
    route = f"projects/{project}/envs"
    for key, value in (("PRST_EDIT", "old"), ("PRST_KEEP", "keep")):
        bench.api("POST", route, 201, dict(key=key, value=value, comment="probe note", is_literal=True))
    return f"/shared-variables/project/{project}", route


def variable_rows(bench, route):
    rows = bench.api("GET", route)
    variables = {row["key"]: stable(row) for row in rows}
    check(len(variables) == len(rows), "The API returned duplicate variable names")
    return variables


def test_PRST_01(bench, page):
    """Reject a duplicate shared variable name after clearing its optional comment."""
    path, route = shared_seed(bench)

    def read():
        return variable_rows(bench, route)

    def open_form():
        row = page.locator(".env-table-item").filter(has=page.get_by_text("PRST_EDIT", exact=True))
        button(row, "Edit environment variable").click()
        return dialog(page, "Edit environment variable")

    visit(bench, page, path)
    before = read()
    bench.step = "Clear the shared variable comment and save"
    form = open_form()
    field(page, "Comment", form).fill("")
    button(form, "Update variable").click()
    wait(lambda: not read()["PRST_EDIT"].get("comment"), "the cleared comment", 30)
    visit(bench, page, path)
    form = open_form()
    check(field(page, "Comment", form).input_value() == "", "The reloaded comment was not cleared")
    after = read()
    unchanged(before["PRST_EDIT"], after["PRST_EDIT"], ("comment",))
    unchanged(before, after, ("PRST_EDIT",))
    bench.step = "Submit a duplicate shared variable name"
    field(page, "Name", form).fill("PRST_KEEP")
    button(form, "Update variable").click()
    rejected(bench, page, read, after, "already exists|already been taken")


def test_PRST_02(bench, page):
    """Preserve quoted whitespace and reject malformed developer view directives."""
    path, route = shared_seed(bench)

    def read():
        return variable_rows(bench, route)

    def open_editor():
        button(page, "Developer view").click()
        return shown(page.locator("textarea#variables").filter(visible=True), "the developer view editor")

    visit(bench, page, path)
    before = read()
    bench.step = "Save a quoted shared variable with surrounding spaces"
    area = open_editor()
    edited, count = re.subn(r"(?m)^PRST_EDIT=.*$", 'PRST_EDIT="  quoted # value  "', area.input_value())
    check(count == 1, "The developer view has no editable value")
    area.fill(edited)
    save_bar(page)
    wait(lambda: read()["PRST_EDIT"].get("value") == "  quoted # value  ", "the quoted value", 30)
    visit(bench, page, path)
    area = open_editor()
    check(re.search(r"""(?m)^PRST_EDIT=(['"])  quoted # value  \1$""", area.input_value()),
          "The reloaded developer view changed value")
    after = read()
    unchanged(before["PRST_EDIT"], after["PRST_EDIT"], ("value",))
    unchanged(before, after, ("PRST_EDIT",))
    bench.step = "Submit a malformed developer view directive"
    area.fill(area.input_value().rstrip("\n") + "\n# coolify: literal=maybe\nPRST_INVALID=no")
    save_bar(page)
    rejected(bench, page, read, after, "must be true or false")


def test_PRST_03(bench, page):
    """Enforce the destination name length limit without changing its network."""
    server = host(bench)
    bench.step = "Create a separate Docker destination"
    created = bench.api("POST", f"servers/{server}/destinations", 201, dict(name=name(), network=name()))
    route = f"destinations/{created['uuid']}"
    path = f"/destination/{created['uuid']}"

    def read():
        return stable(bench.api("GET", route)) | {"ip": bench.api("GET", f"servers/{server}")["ip"]}

    edit(bench, page, path, read, lambda: field(page, "Name"),
         "name", "d" * 255, "d" * 256, r"(name.{0,80}255|255.{0,80}name)")


def test_PRST_04(bench, page):
    """Keep the optional task container unset when changing its timeout."""
    path, route = resource(bench)
    route += "/scheduled-tasks"
    title = name()
    bench.step = "Create a disabled task with no container selection"
    task = bench.api("POST", route, 201, dict(name=title, command="true", frequency="@daily",
                                             enabled=False, timeout=120, container=None))
    read = row_by(bench, route, "uuid", task["uuid"])

    def open_field():
        shown(page.get_by_text(title, exact=True), "the scheduled task").click()
        return field(page, "Timeout (seconds)", dialog(page, "Edit scheduled task"))

    edit(bench, page, path + "/scheduled-tasks", read, open_field,
         "timeout", "60", "59", r"(timeout.{0,80}60|60.{0,80}timeout)")


def test_PRST_05(bench, page):
    """Save a backup schedule and reject an invalid frequency without changing its retention."""
    path, route = resource(bench, database=True)
    route += "/backups"
    bench.step = "Create a disabled backup schedule"
    created = bench.api("POST", route, 201, dict(
        frequency="@daily", enabled=False, timeout=161, database_backup_retention_amount_locally=7))
    read = row_by(bench, route, "uuid", created["uuid"])

    def open_field():
        shown(page.get_by_text(str(read()["frequency"]), exact=True), "the backup schedule").click()
        return field(page, "Frequency", dialog(page, "Edit backup schedule"))

    edit(bench, page, path + "/backups", read, open_field,
         "frequency", "17 2 * * *", "sometimes", "invalid (cron|frequency)|valid cron")


def test_PRST_06(bench, page):
    """Save a persistent volume mount path and reject a relative path."""
    path, route = resource(bench)
    route += "/storages"
    bench.step = "Create a stopped application volume"
    bench.api("POST", route, 201, dict(type="persistent", name=name(), mount_path="/prst-old"))

    def read():
        return stable(bench.api("GET", route)["persistent_storages"][0])

    def mount():
        return shown(page.locator('input[id$=".mountPath"]').filter(visible=True), "the volume mount path")

    edit(bench, page, path + "/persistent-storage", read, mount,
         "mount_path", "/prst.data+new", "relative", "mount path must be an absolute path|valid absolute path")


def test_PRST_07(bench, page):
    """Preserve quoted file content and reject a stale file mount edit."""
    path, route = resource(bench)
    route += "/storages"
    path += "/persistent-storage"
    bench.step = "Create an application file mount"
    created = bench.api("POST", route, 201, dict(type="file", mount_path="/prst.txt", content="initial\n"))
    read = row_by(bench, route, "id", created["id"], "file_storages")

    def open_form():
        button(page, "Storage actions").click()
        shown(page.get_by_text("Edit", exact=True).filter(visible=True), "the file mount edit action").click()
        return field(page, "Content")

    visit(bench, page, path)
    before = read()
    bench.step = "Save the file mount content"
    value = '  "quoted"\nsecond line\n'
    open_form().fill(value)
    button(page, "Save").click()
    wait(lambda: read().get("content") == value, "the saved file content", 30)
    visit(bench, page, path)
    control = open_form()
    check(control.input_value() == value, "The reloaded content changed")
    unchanged(before, read(), ("content",))
    bench.step = "Make the open file mount edit stale"
    bench.api("PATCH", route, 200, dict(type="file", id=created["id"], content="newer content\n"))
    after = read()
    check(after.get("content") == "newer content\n", "The API did not update content")
    control.fill("stale content\n")
    button(page, "Save").click()
    rejected(bench, page, read, after, "changed (elsewhere|since|on the server)|make your change again")


def test_PRST_08(bench, page):
    """Normalize a new tag name and reject the same name after normalization."""
    path = "/tags"
    bench.step = "Create a separate tag to keep"
    bench.api("POST", "tags", 201, dict(name=name()))

    def read():
        rows = bench.api("GET", "tags")
        tags = {row["name"]: stable(row) for row in rows}
        check(len(tags) == len(rows), "The API returned duplicate tag names")
        return tags

    before = read()
    value = name()

    def create_tag(label):
        button(page, "New tag").click()
        form = dialog(page, "New tag")
        field(page, "Name", form).fill(label)
        button(form, "Create tag").click()

    visit(bench, page, path)
    bench.step = "Create a tag with uppercase letters"
    create_tag(value.upper())
    wait(lambda: value in read(), "the normalized tag name", 30)
    visit(bench, page, path)
    shown(page.get_by_text(value, exact=True).filter(visible=True), "the tag after reload")
    after = read()
    unchanged(before, after, (value,))
    bench.step = "Submit the duplicate tag name"
    create_tag(value)
    rejected(bench, page, read, after, "already exists|already been taken")


def test_PRST_09(bench, page):
    """Save an environment name with punctuation and reject a duplicate name."""
    project, env, route = project_fixture(bench)
    bench.step = "Create a second environment with a description"
    uuid = bench.api("POST", route, 201, dict(name=name()))["uuid"]
    bench.api("PATCH", f"{route}/{uuid}", 200, dict(description="keep this description"))
    path = f"/project/{project}/environment/{uuid}/edit"

    def read():
        return stable(bench.api("GET", f"projects/{project}/{uuid}"))

    edit(bench, page, path, read, lambda: field(page, "Name"),
         "name", name() + " + staging", env["name"], "already exists|already been taken")


def test_PRST_10(bench, page):
    """Keep a numeric certificate resolver name after saving proxy settings."""
    server = host(bench)
    proxy(bench)
    route = f"servers/{server}/proxy"
    path = f"/server/{server}/proxy"

    def read():
        return stable(bench.api("GET", route))

    edit(bench, page, path, read, lambda: field(page, "Certificate resolver"),
         "traefik_certificate_resolver", "0", "bad resolver", "certificate resolver.{0,80}(format|invalid|characters)",
         saved_notice="Proxy configuration saved.")


def test_PRST_11(bench, page):
    """Save a memory reservation with an uppercase unit and reject a decimal comma."""
    path, route = resource(bench)
    fields = ("limits_cpus", "limits_cpuset", "limits_cpu_shares", "limits_memory",
              "limits_memory_swap", "limits_memory_swappiness", "limits_memory_reservation")

    def read():
        current = bench.api("GET", route)
        return {key: current[key] for key in fields if key in current}

    edit(bench, page, path + "/resource-limits", read, lambda: field(page, "Memory reservation"),
         "limits_memory_reservation", "128M", "1,5g", "(soft memory limit|memory reservation).{0,100}(unit|format)")
