"""Compare dashboard action feedback with the persisted result."""
import json
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from ..bench import CheckFailed, check, name, open_screen, wait
from .test_image_reports import quoted, row_id, sql
from .test_page_forms import field, save, settle, shown
from .test_page_lists_errors import button, project_resources
from .test_page_new_features import confirmation_dialog, editable_confirmation
from .test_page_team_roles import dismiss_release

# The runner's control-plane container has no service on this port.
DEAD_HTTP = "http://coolify:9"
BUCKET = "fixture-valid-bucket"
INVALID_BUCKET = "INVALID_BUCKET!"


def visit(bench, page, path):
    open_screen(page, path)
    dismiss_release(bench, page)
    settle(page)


def notifications(page):
    return page.locator('[aria-label="Notifications"] .toast-card').filter(visible=True)


def feedback(page, success, failure, *, field_error=None):
    """Return fixed labels. Toast details may include credentials or endpoint values."""
    toasts = notifications(page)

    def result():
        if toasts.filter(has_text=success).count():
            return "success toast"
        if toasts.filter(has_text=failure).count():
            return "error toast"
        if field_error is not None and page.get_by_text(field_error).filter(visible=True).count():
            return "field error"
        return None

    try:
        return wait(result, "dashboard feedback", 12)
    except CheckFailed:
        return "other toast" if toasts.count() else "no feedback"


@contextmanager
def allow_runner_test_host():
    """Use the supported internal host setting for the disposable runner only."""
    saved = sql("SELECT COALESCE(CAST(webhook_allowed_internal_hosts AS TEXT),'') FROM instance_settings WHERE id=0")
    hosts = json.loads(saved) if saved else []
    hosts = hosts or []
    if "coolify" in hosts:
        yield
        return
    sql("UPDATE instance_settings SET webhook_allowed_internal_hosts="
        f"{quoted(json.dumps([*hosts, 'coolify']))} WHERE id=0")
    try:
        yield
    finally:
        restored = quoted(saved) if saved else "NULL"
        sql(f"UPDATE instance_settings SET webhook_allowed_internal_hosts={restored} WHERE id=0")


@contextmanager
def storage(bench, *, previously_usable=False, **values):
    data = {"name": name(), "endpoint": DEAD_HTTP, "key": "fixture-access", "secret": "fixture-placeholder"}
    if values.get("type", "s3") == "s3":
        data.update(bucket=BUCKET, region="us-east-1")
    data.update(values)
    with allow_runner_test_host():
        uuid = bench.api("POST", "s3-storages", 201, data)["uuid"]
        route = "s3-storages/" + uuid
        try:
            if previously_usable:
                storage_id = row_id("s3_storages", uuid)
                sql(f"UPDATE s3_storages SET is_usable=true WHERE id={storage_id}")
            yield route, "/storages/" + uuid
        finally:
            bench.api("DELETE", route)
            bench.api("GET", route, 404)


@contextmanager
def stopped_postgres(bench):
    with project_resources(bench) as (path, _):
        _, _, project, _, env = path.split("/")
        uuid = bench.api("POST", "databases/postgresql", 201,
                         {"name": name(), "project_uuid": project, "environment_uuid": env,
                          "server_uuid": bench.server, "instant_deploy": False})["uuid"]
        route = "databases/" + uuid
        try:
            yield route, f"{path}/database/{uuid}"
        finally:
            bench.api("DELETE", route)
            bench.api("GET", route, 404)


def test_PRFP_60(bench, page):
    """Keep the saved storage status when validation fails on an unsaved bucket edit."""
    with storage(bench, previously_usable=True) as (route, path), stopped_postgres(bench) as (database, _):
        backups = database + "/backups"
        check(bench.api("GET", route)["is_usable"], "The fixture must start with a saved usable status")
        schedule = {"frequency": "0 3 * * *", "enabled": False, "backup_now": False, "save_s3": True,
                    "s3_storage_uuid": route.split("/")[-1]}
        before = bench.api("POST", backups, 201, schedule)["uuid"]
        try:
            check(any(row["uuid"] == before and row["save_s3"] for row in bench.api("GET", backups)),
                  "The initial schedule did not keep the storage enabled")
        finally:
            bench.api("DELETE", f"{backups}/{before}")
        visit(bench, page, path)
        bench.step = "Validate a draft bucket with an invalid name"
        field(page, "Bucket").fill(INVALID_BUCKET)
        button(page, "Validate connection").click()
        reported = feedback(page, "Connection is working.", "Failed to test connection.")
        current = bench.api("GET", route)
        bench.step = "Compare the unsaved validation with a rejected API write"
        bench.api("PATCH", route, 422, {"bucket": INVALID_BUCKET})
        bench.step = "Try to use the same saved storage in a new database backup schedule"
        response = bench.http.post(backups, json=schedule)
        accepted = False
        if response.status_code == 201:
            after = response.json()["uuid"]
            try:
                accepted = any(row["uuid"] == after and row["save_s3"] for row in bench.api("GET", backups))
            finally:
                bench.api("DELETE", f"{backups}/{after}")
        check(current["bucket"] == BUCKET, "Validation saved the draft bucket")
        check(reported == "error toast" and current["is_usable"] and accepted,
              f"Draft validation returned {reported}. Saved storage usable: {current['is_usable']}. "
              f"New backup schedule returned HTTP {response.status_code}. S3 enabled in the new schedule: {accepted}.")


def test_PRFP_62(bench, page):
    """Report a rejected bucket change and preserve the last saved storage values."""
    with storage(bench) as (route, path):
        bench.api("PATCH", route, 422, {"bucket": INVALID_BUCKET})
        visit(bench, page, path)
        bench.step = "Save an invalid bucket together with a new description"
        field(page, "Description").fill(name())
        field(page, "Bucket").fill(INVALID_BUCKET)
        save(bench, page)
        error = re.compile(r"bucket.*(invalid|only|lowercase|allowed|letters|must)|invalid.*bucket", re.I)
        reported = feedback(page, "Storage settings updated", error, field_error=error)
        current = bench.api("GET", route)
        check(current["bucket"] == BUCKET and not current["description"],
              "The rejected storage update partly saved its changes")
        check(reported in ("error toast", "field error"), f"The rejected storage save produced {reported}.")
        visit(bench, page, path)
        check(field(page, "Bucket").input_value() == BUCKET, "The storage form did not show the saved bucket after reload")


def deletion_step(page, trigger, title, final_action, label):
    button(page, trigger).click()
    dialog = confirmation_dialog(page, title)
    editable = editable_confirmation(dialog)
    continue_button = dialog.get_by_role("button", name="Continue", exact=True).filter(visible=True)
    shown(editable.or_(continue_button), "the confirmation input or Continue button")
    if not editable.count():
        continue_button.first.click()
    shown(editable, "the editable confirmation field").fill(label)
    return button(dialog, final_action)


@contextmanager
def private_key(bench):
    label = name()
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "key"
        result = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)],
                                capture_output=True, timeout=12)
        check(result.returncode == 0, "Fixture key generation failed")
        uuid = bench.api("POST", "security/keys", 201, {"name": label, "private_key": path.read_text()})["uuid"]
    route = "security/keys/" + uuid
    try:
        yield route, uuid, label
    finally:
        if bench.http.get(route).status_code == 200:
            bench.api("DELETE", route)
        bench.api("GET", route, 404)


def test_PRFP_63(bench, page):
    """Explain the failed deletion when an unused key gains a storage reference during confirmation."""
    with allow_runner_test_host(), private_key(bench) as (route, uuid, label):
        visit(bench, page, "/security/private-key")
        button(page, "Edit " + label).click()
        submit = deletion_step(page, "Delete", "Confirm Private Key Deletion?", "Delete private key", label)
        bench.step = "Attach the key to a new storage while the dashboard confirmation stays open"
        data = {"name": name(), "type": "sftp", "endpoint": "sftp://coolify:9/fixture",
                "key": "fixture-user", "private_key_uuid": uuid}
        using = "s3-storages/" + bench.api("POST", "s3-storages", 201, data)["uuid"]
        try:
            bench.api("DELETE", route, 422)
            bench.step = "Complete the stale confirmation and compare the dashboard with the API refusal"
            submit.click()
            reported = feedback(page, re.compile(r"private key (was )?deleted", re.I),
                                re.compile(r"currently used|in use|cannot be deleted", re.I))
            check(reported == "error toast", f"The private key deletion refusal produced {reported}.")
            bench.api("GET", route)
            check(bench.api("GET", using)["private_key_uuid"] == uuid, "The storage no longer references the key")
        finally:
            bench.api("DELETE", using)
            bench.api("GET", using, 404)


def test_PRFP_64(bench, page):
    """Explain a project deletion refusal when a resource appears during confirmation."""
    with project_resources(bench) as (path, app):
        project = path.split("/")[2]
        route = "projects/" + project
        edit_path = f"/project/{project}/edit"
        label = bench.api("GET", route)["name"]
        visit(bench, page, edit_path)
        submit = deletion_step(page, "Delete Project", "Confirm Project Deletion?", "Permanently Delete", label)
        bench.step = "Add a stopped application while deletion confirmation stays open"
        application, _ = app()
        bench.api("DELETE", route, 400)
        bench.step = "Complete the stale confirmation and compare the dashboard with the API refusal"
        submit.click()
        reported = feedback(page, re.compile(r"Project (was )?deleted", re.I),
                            re.compile(r"has (defined resources|resources defined)|delete them first", re.I))
        check(reported == "error toast", f"The project deletion refusal produced {reported}.")
        check(urlsplit(page.url).path == edit_path, "The dashboard left the editor after refusing deletion")
        bench.api("GET", route)
        bench.api("GET", application)


def save_bar_visible(page):
    active = page.locator(".is-dirty:not(.is-saving)").get_by_role(
        "button", name=re.compile(r"^Save changes(?:\s+Enter)?$")).filter(visible=True)
    return active.evaluate_all("""buttons => buttons.some(button =>
        Number(getComputedStyle(button.closest('.is-dirty')).opacity) >= 0.99)""")


def edit_description_control(bench, page):
    bench.step = "Edit the description and verify the save bar appears"
    description = name()
    field(page, "Description").fill(description)
    wait(lambda: save_bar_visible(page), "the visible save bar after editing the description", 15)
    return description


def test_PRFP_68(bench, page):
    """Keep Save changes available after checking an unsaved invalid S3 bucket."""
    with storage(bench) as (route, path):
        visit(bench, page, path)
        description = edit_description_control(bench, page)
        bench.step = "Edit the bucket, then validate without saving"
        field(page, "Bucket").fill(INVALID_BUCKET)
        button(page, "Validate connection").click()
        reported = feedback(page, "Connection is working.", "Failed to test connection.")
        settle(page)
        page.wait_for_timeout(1100)
        current = bench.api("GET", route)
        check(current["bucket"] == BUCKET and current["description"] != description,
              "Checking the connection saved a draft field")
        check(reported == "error toast", f"The invalid validation request produced {reported}.")
        check(save_bar_visible(page),
              "Save changes disappeared after validation, while the edited description is still unsaved.")


def test_PRFP_69(bench, page):
    """Keep Save changes available after editing the S3 endpoint port."""
    with storage(bench) as (route, path):
        visit(bench, page, path)
        description = edit_description_control(bench, page)
        bench.step = "Change the endpoint port after the description edit"
        port = field(page, "Port")
        port.fill("10")
        port.press("Tab")
        settle(page)
        page.wait_for_timeout(1100)
        check(port.input_value() == "10", "The editor discarded the new endpoint port")
        current = bench.api("GET", route)
        check(current["endpoint"] == DEAD_HTTP and current["description"] != description,
              "Editing the port saved a draft field without confirmation")
        check(save_bar_visible(page), "The new port is in the form, but Save changes is hidden.")


def test_PRFP_70(bench, page):
    """Keep Save changes available after selecting a new SFTP login key."""
    with private_key(bench) as (_, _, label), storage(
        bench, type="sftp", endpoint="sftp://coolify:9/fixture"
    ) as (route, path):
        visit(bench, page, path)
        description = edit_description_control(bench, page)
        bench.step = "Switch from a password to a fixture private key"
        shown(page.locator("#sftpAuth-trigger"), "the SFTP authentication selector").click()
        shown(page.get_by_role("option", name="Private key", exact=True), "the private key authentication option").click()
        shown(page.locator("#privateKeyId-trigger"), "the SFTP private key selector").click()
        shown(page.get_by_role("option").filter(has_text=label), "the fixture key option").click()
        settle(page)
        page.wait_for_timeout(1100)
        current = bench.api("GET", route)
        check(not current["private_key_uuid"] and current["description"] != description,
              "Selecting the key saved a draft field without confirmation")
        check(save_bar_visible(page), "After selecting the new login key, Save changes is hidden.")
