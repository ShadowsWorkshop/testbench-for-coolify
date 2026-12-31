"""Probe database settings saves and backup execution refresh."""
import re

from ..bench import CheckFailed, check, name, wait
from ..running import host
from .test_page_forms import field, shown, visit
from .test_page_settings import button, dialog, project_fixture, resource, row_by, save_bar


LOCAL_RETENTION = "database_backup_retention_amount_locally"
BACKUP_FIELDS = (
    LOCAL_RETENTION, "database_backup_retention_days_locally", "database_backup_retention_max_storage_locally",
    "database_backup_retention_amount_s3", "database_backup_retention_days_s3", "database_backup_retention_max_storage_s3",
    "enabled", "frequency", "databases_to_backup", "dump_all", "timeout", "missing_backup_notification_days",
    "save_s3", "disable_local_backup", "s3_storage_uuid", "s3_storage_uuids",
)


def database_form(bench, engine="postgresql"):
    if engine == "postgresql":
        return resource(bench, database=True)

    server = host(bench)
    project, env, _ = project_fixture(bench)
    bench.step = "Create the stopped database on the default destination"
    destinations = bench.api("GET", f"servers/{server}/destinations")
    destination = next((row for row in destinations if row["network"] == "coolify"), None)
    check(destination is not None, "The default Docker destination is missing")
    image = {"mysql": "mysql:8.4.7", "redis": "redis:7.4.7-alpine"}[engine]
    data = dict(project_uuid=project, environment_name=env["name"], server_uuid=server,
                destination_uuid=destination["uuid"], name=name(), image=image)
    uuid = bench.api("POST", f"databases/{engine}", 201, data)["uuid"]
    return f"/project/{project}/environment/{env['uuid']}/database/{uuid}", f"databases/{uuid}"


def running_database(bench, route):
    bench.step = "Start the PostgreSQL fixture"
    bench.api("POST", route + "/start", 200, {})
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "a running database", 120)


def backup_schedule(bench, route):
    bench.step = "Create a disabled local backup schedule"
    route += "/backups"
    schedule = bench.api("POST", route, 201, dict(
        enabled=False, frequency="@daily", save_s3=False, dump_all=False,
        database_backup_retention_amount_locally=5))
    return route, schedule["uuid"]


def open_schedule(page):
    # PHP database/scheduled-backups.blade.php:19,113.
    # Go database-backups/ScheduleList.svelte:111 and ScheduleDialog.svelte:61.
    shown(page.get_by_text("@daily", exact=True).filter(visible=True), "the backup schedule").click()
    return dialog(page, "Edit backup schedule")


def local_retention(page, form):
    # PHP database/backup-edit/retention.blade.php:7 and Go settings/backup/BackupSchedule.svelte:253.
    return field(page, "Backups to keep", form)


def check_backup_fields(before, after, *edited):
    changed = sorted(key for key in BACKUP_FIELDS if key not in edited and before.get(key) != after.get(key))
    check(not changed, "The backup save changed " + ", ".join(changed))


def alerts(page):
    # PHP components/toast.blade.php:102 and Go ui/Toaster.svelte:49.
    return page.get_by_role("region", name="Notifications").get_by_role("alert").filter(visible=True)


def test_PRPK_01(bench, page):
    """Add a PostgreSQL init script without saving an open general form edit."""
    path, route = database_form(bench)
    visit(bench, page, path)
    before = bench.api("GET", route)
    bench.step = "Edit the description without submitting the general form"
    # PHP database/postgresql/general.blade.php:15,127–133.
    # Go resource/sections/DatabaseGeneral.svelte:550,619–624.
    field(page, "Description").fill("Leave this draft unsaved")
    bench.step = "Submit only the initialization script form"
    button(page, "+ Add").click()
    modal = dialog(page, "New initialization script")
    filename = name() + ".sql"
    field(page, "Filename", modal).fill(filename)
    field(page, "Content", modal).fill("SELECT 1;\n")
    button(modal, "Add script").click()

    def saved():
        row = bench.api("GET", route)
        scripts = row.get("init_scripts") or []
        return row if any(script.get("filename") == filename for script in scripts) else None

    bench.step = "Check the script and the stored description"
    after = wait(saved, "the saved initialization script in the API", 30)
    check(after.get("description") == before.get("description"), "The init script save also saved description")


def test_PRPK_02(bench, page):
    """Apply the API public port range to the MySQL general form."""
    path, route = database_form(bench, "mysql")
    visit(bench, page, path)
    bench.step = "Confirm that the API rejects a public port below its minimum"
    before = bench.api("GET", route)
    bench.api("PATCH", route, 422, {"public_port": 1023})
    bench.step = "Submit the same port while the database is private"
    # PHP database/mysql/general.blade.php:79 and Go resource/sections/DatabaseGeneral.svelte:584.
    field(page, "Public port").fill("1023")
    save_bar(page)
    # PHP Database/Mysql/General.php:208 and Go resources/database_form.go:309.
    success = page.get_by_role("region", name="Notifications").get_by_text("Database updated.", exact=True)
    shown(alerts(page).or_(success.filter(visible=True)), "the database save result")
    bench.step = "Compare public access and credentials through the API"
    after = bench.api("GET", route)
    check(after.get("public_port") == before.get("public_port"), "The form saved public_port after the API refused it with HTTP 422")
    for key in ("is_public", "mysql_user", "mysql_password", "mysql_root_password"):
        check(after.get(key) == before.get(key), f"The form changed {key} without an edit")
    check(alerts(page).count() > 0, "The form reported success for the rejected public_port")


def test_PRPK_03(bench, page):
    """Keep a Redis configuration draft unsaved after port mapping validation fails."""
    path, route = database_form(bench, "redis")
    visit(bench, page, path)
    before = bench.api("GET", route)
    bench.step = "Submit a configuration draft with an invalid port mapping"
    # PHP database/redis/general.blade.php:88,114 and Go resource/sections/DatabaseGeneral.svelte:88,586,603.
    config = field(page, "Custom Redis / Valkey configuration")
    mapping = field(page, "Port mappings")
    config.fill("timeout 300")
    mapping.fill("missing-container-port")
    save_bar(page)
    # PHP components/forms/input.blade.php:120 and Go ui/Input.svelte:205.
    errors = alerts(page).or_(page.locator(".text-red-500.label-text-alt").filter(visible=True))
    shown(errors, "the port mapping validation error")
    bench.step = "Check the API and the unsaved state"
    after = bench.api("GET", route)
    for key in ("redis_conf", "redis_password", "ports_mappings"):
        check(after.get(key) == before.get(key), f"The rejected save changed {key}")
    check(config.input_value() == "timeout 300", "The rejected save discarded the redis_conf draft")
    check(mapping.input_value() == "missing-container-port", "The rejected save discarded the ports_mappings draft")
    # PHP components/unsaved-bar.blade.php:46,69–73 and Go ui/UnsavedBar.svelte:70,78–82.
    pending = page.locator(".is-dirty").get_by_role("button", name=re.compile(r"^Save changes(?:\s+Enter)?$"))
    try:
        shown(pending.filter(visible=True), "the save action for the refused Redis draft")
    except CheckFailed:
        raise CheckFailed("The rejected save hid Save changes while redis_conf and ports_mappings were still unsaved") from None


def test_PRPK_04(bench, page):
    """Reject a negative local backup retention count in the dashboard."""
    path, route = database_form(bench)
    api, uuid = backup_schedule(bench, route)
    read = row_by(bench, api, "uuid", uuid)
    before = read()
    bench.step = "Confirm that the API rejects a negative retention count"
    bench.api("PATCH", f"{api}/{uuid}", 422, {LOCAL_RETENTION: -1})
    visit(bench, page, path + "/backups")
    form = open_schedule(page)
    bench.step = "Try to save a negative local retention count"
    local_retention(page, form).fill("-1")
    save_bar(page)
    # PHP Database/BackupEdit.php:385 and Go web/backups/database.go:650.
    success = page.get_by_role("region", name="Notifications").get_by_text("Backup updated successfully.", exact=True)
    errors = alerts(page).or_(form.locator(".text-red-500.label-text-alt").filter(visible=True))
    shown(errors.or_(success.filter(visible=True)), "the backup save result")
    bench.step = "Compare the retention schedule through the API"
    after = read()
    check(after.get(LOCAL_RETENTION) != -1,
          "The form saved a negative database_backup_retention_amount_locally after API HTTP 422")
    check_backup_fields(before, after)
    check(errors.count() > 0, "The form reported success for the rejected retention count")


def test_PRPK_05(bench, page):
    """Switch a backup to all databases without committing a pending retention edit."""
    path, route = database_form(bench)
    api, uuid = backup_schedule(bench, route)
    read = row_by(bench, api, "uuid", uuid)
    before = read()
    visit(bench, page, path + "/backups")
    form = open_schedule(page)
    bench.step = "Edit retention without using Save changes"
    local_retention(page, form).fill("13")
    bench.step = "Switch database selection to all databases"
    # PHP backup-edit/general.blade.php:34–36 and components/forms/listbox.blade.php:244,299.
    # Go database-backups/ScheduleDialog.svelte:45–47 and ui/Listbox.svelte:266,330.
    form.locator("#dumpAll-trigger").click()
    shown(page.get_by_role("option", name="All databases", exact=True).filter(visible=True), "the all databases option").click()

    def saved():
        row = read()
        return row if row.get("dump_all") else None

    bench.step = "Compare dump_all and the unsubmitted fields through the API"
    after = wait(saved, "the saved dump_all setting", 30)
    check_backup_fields(before, after, "dump_all")


def test_PRPK_06(bench, page):
    """Refresh the execution total when a manual backup reaches the execution list."""
    path, route = database_form(bench)
    running_database(bench, route)
    api, uuid = backup_schedule(bench, route)
    visit(bench, page, path + "/backups")
    # PHP database/backup/index.blade.php:39–41 and Go pages/Resource/DatabaseBackups.svelte:135–137.
    total = page.get_by_text("Total executions", exact=True).locator("..").locator("p").last
    check(total.inner_text().strip() == "0", "The new schedule has an unexpected execution total")
    form = open_schedule(page)
    bench.step = "Queue a backup from the schedule dialog"
    # PHP database/backup-now-button.blade.php:4 and Go settings/backup/BackupSchedule.svelte:199.
    button(form, "Back up now").click()

    def executions():
        rows = bench.api("GET", f"{api}/{uuid}/executions")
        return rows["executions"] if isinstance(rows, dict) else rows

    bench.step = "Wait for an execution in the API"
    rows = wait(executions, "the manual backup execution in the API", 90)
    # PHP components/modal-input.blade.php:33 and Go ui/Modal.svelte:104.
    page.keyboard.press("Escape")
    bench.step = "Check that the execution list includes the API run"
    # PHP database/backup/execution-history.blade.php:38,92–93 and components/application/settings-section.blade.php:17.
    # Go database-backups/ExecutionHistory.svelte:95,114–115 and ui/SettingsSection.svelte:58.
    execution_list = page.locator('section[data-settings-section-title="Executions"]')
    shown(execution_list.get_by_text("@daily", exact=True).filter(visible=True), "the manual backup in the execution list")
    bench.step = "Compare the execution total without reloading the page"
    try:
        wait(lambda: total.inner_text().strip() == str(len(rows)), "the updated backup execution total", 30)
    except CheckFailed:
        visit(bench, page, path + "/backups")
        check(total.inner_text().strip() == str(len(executions())), "Total executions differed from the API after reload")
        raise CheckFailed("Total executions updated only after reload while the list already showed the run") from None


def test_PRPK_08(bench, page):
    """Keep remote storage unselected when saving local backup retention."""
    path, route = database_form(bench)
    api, uuid = backup_schedule(bench, route)
    read = row_by(bench, api, "uuid", uuid)
    bench.step = "Register a storage choice for a disabled backup schedule"
    # SafeWebhookUrl validates a public IP literal without DNS. The API only stores it,
    # and a disabled local-only schedule never connects to the endpoint.
    bench.api("POST", "s3-storages", 201, dict(
        name=name(), endpoint="https://1.1.1.1", bucket="bench-probe",
        region="us-east-1", key="fixture-key", secret="fixture-secret", is_usable=True))
    before = read()
    check(not before.get("s3_storage_uuids"), "The new schedule already has a storage selection")
    visit(bench, page, path + "/backups")
    form = open_schedule(page)
    bench.step = "Save only the local retention count"
    local_retention(page, form).fill("8")
    save_bar(page)

    def saved():
        row = read()
        return row if row.get(LOCAL_RETENTION) == 8 else None

    bench.step = "Check local retention and the remote storage choice in the API"
    after = wait(saved, "the saved local retention", 30)
    check(after.get("s3_storage_uuids") == before.get("s3_storage_uuids"), "The retention save selected S3 storage")
    check(after.get("save_s3") == before.get("save_s3"), "The retention save changed save_s3")
