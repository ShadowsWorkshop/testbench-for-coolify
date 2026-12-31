"""Check dashboard settings against the public API."""
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError

from ..bench import CheckFailed, check, name, wait
from ..running import host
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
    # PHP components/unsaved-bar.blade.php:69 and Go ui/UnsavedBar.svelte:78
    # include the Enter shortcut in the button's accessible name.
    save = page.get_by_role("button", name=re.compile(r"^Save changes(?:\s+Enter)?$")).filter(visible=True)
    shown(save, "the Save changes button").click()


def project_fixture(bench):
    bench.step = "Create the project and environment"
    project = bench.project()
    route = f"projects/{project}/environments"
    return project, bench.api("GET", route)[0], route


def resource(bench, database=False):
    server = host(bench)
    project, env, _ = project_fixture(bench)
    bench.step = "Find the default Docker destination"
    destinations = bench.api("GET", f"servers/{server}/destinations")
    destination = next((row for row in destinations if row["network"] == "coolify"), None)
    check(destination is not None, "The default Docker destination is missing")
    where = dict(project_uuid=project, environment_uuid=env["uuid"], server_uuid=server, name=name())
    # PRST-03 adds another network. Both create APIs require a destination UUID in that case.
    where["destination_uuid"] = destination["uuid"]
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


def submit_request(page, click, go_path):
    # PHP CheckForcePasswordReset.php:21 identifies the Livewire update route.
    # Go bootstrap/web/generated.json:283,348,547,1049 declares these form POST routes.
    def is_submit(reply):
        path = urlsplit(reply.url).path
        return reply.request.method == "POST" and (
            re.fullmatch(r"/livewire(?:-[a-z0-9]+)?/update", path) or path == go_path
        )

    try:
        with page.expect_response(is_submit, timeout=30_000) as response:
            click()
        return response.value.status
    except BrowserError:
        raise CheckFailed("The form submit did not return a response") from None


def duplicate_error(page, form, message):
    # PHP components/toast.blade.php:102 and forms/input.blade.php:120.
    # Go ui/Toaster.svelte:49 and ui/Input.svelte:205.
    errors = page.get_by_role("alert").or_(form.locator(".text-red-500.label-text-alt")).filter(visible=True)
    try:
        shown(errors, "the duplicate name error")
    except CheckFailed:
        raise CheckFailed(message) from None


def edit(bench, page, path, read, open_field, key, valid, invalid, error):
    visit(bench, page, path)
    before = read()
    check(key in before, f"The API does not expose {key}")
    try:
        bench.step = "Change " + key + " and save"
        open_field().fill(valid)
        save_bar(page)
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
    check(len(variables) == len(rows), "The API saved a duplicate shared variable name")
    return variables


def test_PRST_01(bench, page):
    """Reject a duplicate shared variable name after clearing its optional comment."""
    path, route = shared_seed(bench)

    def read():
        return variable_rows(bench, route)

    def open_form():
        # PHP environment-variable/show.blade.php:21,133,138 and Go env-vars/EnvVarRow.svelte:207,279,282.
        row = page.locator('.env-table-item[data-env-key="PRST_EDIT"]')
        button(row, "Edit environment variable").click()
        form = dialog(page, "Edit environment variable")
        # PHP environment-variable/show.blade.php:196–202 renders a placeholder until loadValues completes.
        # Go env-vars/EnvVarRow.svelte:134–152,338–345 fetches the value before rendering the input.
        value = field(page, "Value", form)
        wait(lambda: value.is_enabled() and value.input_value() == "old", "the loaded shared variable value", 30)
        return form

    def update(form):
        save = button(form, "Update variable")
        wait(save.is_enabled, "the enabled shared variable update button", 30)
        try:
            save.click()
        except BrowserError:
            raise CheckFailed("The shared variable update button could not be clicked") from None

    visit(bench, page, path)
    before = read()
    bench.step = "Clear the shared variable comment and save"
    # PHP environment-variable/show.blade.php:146,148,359 and Go EnvVarRow.svelte:297,299,463.
    form = open_form()
    field(page, "Comment", form).fill("")
    update(form)
    wait(lambda: not read()["PRST_EDIT"].get("comment"), "the cleared comment", 30)
    visit(bench, page, path)
    form = open_form()
    check(field(page, "Comment", form).input_value() == "", "The reloaded comment was not cleared")
    after = read()
    unchanged(before["PRST_EDIT"], after["PRST_EDIT"], ("comment",))
    unchanged(before, after, ("PRST_EDIT",))
    bench.step = "Submit a duplicate shared variable name"
    field(page, "Name", form).fill("PRST_KEEP")
    status = submit_request(page, lambda: update(form), f"/shared-variables/variables/{after['PRST_EDIT']['id']}/update")
    bench.step = "Check the duplicate name error and the API"
    unchanged(after, read())
    duplicate_error(page, form, f"The duplicate shared variable name was refused without a visible error after HTTP {status}")


def test_PRST_02(bench, page):
    """Preserve quoted whitespace and reject malformed developer view directives."""
    path, route = shared_seed(bench)

    def read():
        return variable_rows(bench, route)

    def open_editor():
        # PHP components/shared-variables/editor.blade.php:44 and Go SharedVariables/Editor.svelte:106.
        button(page, "Developer view").click()
        # PHP components/shared-variables/editor.blade.php:166 and forms/textarea.blade.php:84.
        # Go env-vars/EnvVarBulkEditor.svelte:83 and ui/Textarea.svelte:159.
        return shown(page.locator('textarea[name="variables"]').filter(visible=True), "the developer view editor")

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

    visit(bench, page, path)
    before = read()
    valid, invalid = "d" * 255, "e" * 256
    bench.step = "Save a name at the destination limit"
    # PHP destination/show.blade.php:70 and Go Destination/Show.svelte:101.
    field(page, "Name").fill(valid)
    submit_request(page, lambda: save_bar(page), path)
    visit(bench, page, path)
    control = field(page, "Name")
    saved = read()
    check(saved.get("name") == valid and control.input_value() == valid, "The destination did not keep the valid name")
    unchanged(before, saved, ("name",))

    bench.step = "Submit a destination name over the limit"
    control.fill(invalid)
    status = submit_request(page, lambda: save_bar(page), path)
    bench.step = "Classify the stored name and visible error"
    after = read()
    stored = after.get("name")
    if stored == invalid:
        storage = "The API saved the full 256-character name."
    elif isinstance(stored, str) and stored and invalid.startswith(stored):
        storage = "The API truncated the 256-character name."
    elif stored == saved["name"]:
        storage = "The API kept the previous name."
    else:
        storage = "The API stored a different name."

    # PHP components/toast.blade.php:102 and forms/input.blade.php:120.
    # Go ui/Toaster.svelte:49 and ui/Input.svelte:205.
    errors = page.get_by_role("alert").or_(page.locator(".text-red-500.label-text-alt")).filter(visible=True)
    # PHP components/error-page.blade.php:15,19 and Go pages/Error.svelte:32–36.
    error_page = page.locator(".error-shell .error-code").filter(has_text=re.compile(r"^5\d\d$"), visible=True)
    try:
        shown(errors.or_(error_page), "an error for the destination name")
    except CheckFailed:
        pass
    if error_page.count():
        display = "The page showed a server error page."
    elif status >= 500:
        display = f"The save returned HTTP {status} without a server error page."
        if errors.count():
            display += " The form showed an error."
    elif errors.count():
        display = "The form showed an error."
    else:
        display = "The page showed no error."

    check(stored == saved["name"] and status < 500 and errors.count() > 0 and not error_page.count(),
          f"{storage} {display}")
    unchanged(saved, after)


def test_PRST_05(bench, page):
    """Save a backup schedule and reject an invalid frequency without changing its retention."""
    path, route = resource(bench, database=True)
    route += "/backups"
    bench.step = "Create a disabled backup schedule"
    created = bench.api("POST", route, 201, dict(
        frequency="@daily", enabled=False, timeout=161, database_backup_retention_amount_locally=7))
    read = row_by(bench, route, "uuid", created["uuid"])

    def open_field():
        # PHP database/scheduled-backups.blade.php:19,113 and backup-edit/general.blade.php:101.
        # Go database-backups/ScheduleList.svelte:111, ScheduleDialog.svelte:61 and BackupSchedule.svelte:207.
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
        # PHP storages/all.blade.php:276 and Go persistent-storage/VolumeTable.svelte:378.
        return shown(page.get_by_placeholder("/path/in/container", exact=True).filter(visible=True),
                     "the volume mount path")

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
        # PHP service/file-storage.blade.php:23,95,97,190,208 and Go FileMountRow.svelte:59,171,173,201,206,223.
        button(page, "Storage actions").click()
        shown(page.get_by_text("Edit", exact=True).filter(visible=True), "the file mount edit action").click()
        return dialog(page, "/prst.txt")

    visit(bench, page, path)
    before = read()
    bench.step = "Save the file mount content"
    value = '  "quoted"\nsecond line\n'
    form = open_form()
    field(page, "Content", form).fill(value)
    status = submit_request(page, lambda: button(form, "Save").click(), path + "/file-save")
    bench.step = "Compare the saved file content through the API"
    content = read().get("content")
    # Go websession/input.go:317–322 trims request strings before volumes/actions.go:594 reads content.
    if content == value.strip():
        raise CheckFailed("The file save removed the leading spaces and trailing line end")
    if content == value.lstrip(" "):
        raise CheckFailed("The file save removed the leading spaces")
    if content == value.removesuffix("\n"):
        raise CheckFailed("The file save removed the trailing line end")
    if content == value.replace("\n", "\r\n"):
        raise CheckFailed("The file mount editor replaced LF with CRLF")
    if content == value.replace("\n", "\r"):
        raise CheckFailed("The file mount editor replaced LF with CR")
    if isinstance(content, str) and content.replace("\r\n", "\n").replace("\r", "\n") == value:
        raise CheckFailed("The file mount editor saved mixed line endings")
    check(content != before.get("content"), f"The file save left content unchanged after HTTP {status}")
    check(content == value, "The file save changed content")
    visit(bench, page, path)
    form = open_form()
    control = field(page, "Content", form)
    check(control.input_value() == value, "The reloaded content changed")
    unchanged(before, read(), ("content",))
    bench.step = "Make the open file mount edit stale"
    # PHP app/Http/Middleware/TrimStrings.php:14–21 does not exempt API content.
    bench.api("PATCH", route, 200, dict(type="file", id=created["id"], content="newer content"))
    after = read()
    check(after.get("content") == "newer content", "The API did not update content")
    control.fill("stale content\n")
    submit_request(page, lambda: button(form, "Save").click(), path + "/file-save")
    rejected(bench, page, read, after, "changed (elsewhere|since|on the server)|make your change again")


def test_PRST_08(bench, page):
    """Normalize a new tag name and reject the same name after normalization."""
    path = "/tags"
    bench.step = "Create a separate tag to keep"
    bench.api("POST", "tags", 201, dict(name=name()))

    def read():
        rows = bench.api("GET", "tags")
        tags = {row["name"]: stable(row) for row in rows}
        check(len(tags) == len(rows), "The API saved a duplicate tag name")
        return tags

    before = read()
    value = name()

    def tag_form(label):
        # PHP tags/show.blade.php:25,29 and partials/new-tag-form.blade.php:2,5.
        # Go Tags/Show.svelte:171,175 and canvas/NewTagForm.svelte:19,23.
        button(page, "New tag").click()
        form = dialog(page, "New tag")
        field(page, "Name", form).fill(label)
        return form

    visit(bench, page, path)
    bench.step = "Create a tag with uppercase letters"
    button(tag_form(value.upper()), "Create tag").click()
    wait(lambda: value in read(), "the normalized tag name", 30)
    visit(bench, page, path)
    # PHP tags/show.blade.php:108,149 and Go Tags/Show.svelte:216,255.
    shown(page.get_by_text(value, exact=True).filter(visible=True), "the tag after reload")
    after = read()
    unchanged(before, after, (value,))
    bench.step = "Submit the duplicate tag name"
    form = tag_form(value)
    status = submit_request(page, lambda: button(form, "Create tag").click(), "/tags")
    bench.step = "Check the duplicate tag name through the API"
    unchanged(after, read())
    duplicate_error(page, form, f"The duplicate tag name was refused without a visible error after HTTP {status}")


def test_PRST_09(bench, page):
    """Save an environment name with punctuation and reject a duplicate name."""
    project, env, route = project_fixture(bench)
    bench.step = "Create a second environment with a description"
    uuid = bench.api("POST", route, 201, dict(name=name()))["uuid"]
    bench.api("PATCH", f"{route}/{uuid}", 200, dict(description="keep this description"))
    path = f"/project/{project}/environment/{uuid}/edit"

    def read():
        return stable(bench.api("GET", f"projects/{project}/{uuid}"))

    # PHP project/environment-edit.blade.php:33 and Go Project/EnvironmentEdit.svelte:72.
    edit(bench, page, path, read, lambda: field(page, "Name"),
         "name", name() + " + staging", env["name"], "already exists|already been taken")


def test_PRST_11(bench, page):
    """Save a memory reservation with an uppercase unit and reject a decimal comma."""
    path, route = resource(bench)
    fields = ("limits_cpus", "limits_cpuset", "limits_cpu_shares", "limits_memory",
              "limits_memory_swap", "limits_memory_swappiness", "limits_memory_reservation")

    def read():
        current = bench.api("GET", route)
        return {key: current[key] for key in fields if key in current}

    # PHP project/shared/resource-limits.blade.php:31 and Go ResourceLimits.svelte:78.
    edit(bench, page, path + "/resource-limits", read, lambda: field(page, "Memory reservation"),
         "limits_memory_reservation", "128M", "1,5g", "(soft memory limit|memory reservation).{0,100}(unit|format)")
