"""Compare dashboard action feedback with the persisted result."""
import json
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from ..bench import CheckFailed, check, name, open_screen, wait
from .test_image_reports import quoted, sql
from .test_page_forms import field, save, settle, shown
from .test_page_lists_errors import button, project_resources
from .test_page_new_features import confirmation_dialog, editable_confirmation
from .test_page_team_roles import dismiss_release, fixture_team, fixture_token, fixture_user, signed_in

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


def feedback(page, success, failure, *, field_error=None, queued=None):
    """Return fixed labels. Toast details may include credentials or endpoint values."""
    toasts = notifications(page)

    def result():
        if toasts.filter(has_text=success).count():
            return "success toast"
        if queued is not None and toasts.filter(has_text=queued).count():
            return "queued toast"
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
def storage(bench, **values):
    data = {"name": name(), "endpoint": DEAD_HTTP, "bucket": BUCKET, "region": "us-east-1",
            "key": "fixture-access", "secret": "fixture-placeholder"} | values
    with allow_runner_test_host():
        uuid = bench.api("POST", "s3-storages", 201, data)["uuid"]
        route = "s3-storages/" + uuid
        try:
            yield route, "/storages/" + uuid
        finally:
            bench.api("DELETE", route)
            bench.api("GET", route, 404)


def test_PRFP_60(bench, page):
    """Keep the saved storage status when validation fails on an unsaved bucket edit."""
    with storage(bench, is_usable=True) as (route, path):
        check(bench.api("GET", route)["is_usable"], "The fixture must start with a saved usable status")
        visit(bench, page, path)
        bench.step = "Validate a draft bucket with an invalid name"
        field(page, "Bucket").fill(INVALID_BUCKET)
        button(page, "Validate connection").click()
        reported = feedback(page, "Connection is working.", "Failed to test connection.")
        current = bench.api("GET", route)
        bench.step = "Compare the unsaved validation with a rejected API write"
        bench.api("PATCH", route, 422, {"bucket": INVALID_BUCKET})
        check(current["bucket"] == BUCKET, "Validation saved the draft bucket")
        check(reported == "error toast" and current["is_usable"],
              f"Draft validation returned {reported}. The saved storage is_usable is {current['is_usable']}.")


def test_PRFP_61(bench, browser):
    """Distinguish queuing a test webhook from delivering it to an unreachable endpoint."""
    with allow_runner_test_host(), fixture_team() as (team, _):
        with fixture_user(team, "admin") as (user, email), signed_in(bench, browser, email) as page:
            bearer = fixture_token(user, team, ["read", "write"])
            route = "notifications/webhook"
            bench.api("PATCH", route, 200, {"webhook_enabled": True, "webhook_url": DEAD_HTTP}, bearer=bearer)
            visit(bench, page, "/notifications/webhook")
            bench.step = "Send a test to the local runner endpoint with no receiving service"
            button(page, "Send test").click()
            reported = feedback(page, "Test notification sent.",
                                re.compile(r"could not|failed|unable|refused|timed out", re.I),
                                queued=re.compile(r"queued", re.I))
            check(bench.api("GET", route, bearer=bearer)["webhook_enabled"],
                  "Sending a test changed the saved webhook configuration")
            check(reported in ("error toast", "queued toast"), f"The unreachable test endpoint produced {reported}.")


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


def stale_container_delete(bench, page, *, environment):
    with project_resources(bench) as (path, app):
        _, _, project, _, env = path.split("/")
        route = f"projects/{project}/{env}" if environment else "projects/" + project
        title = "Environment" if environment else "Project"
        edit_path = path + "/edit" if environment else f"/project/{project}/edit"
        label = bench.api("GET", route)["name"]
        visit(bench, page, edit_path)
        submit = deletion_step(page, "Delete" if environment else "Delete Project",
                               f"Confirm {title} Deletion?", "Permanently Delete", label)
        bench.step = "Add a stopped application while deletion confirmation stays open"
        application, _ = app()
        bench.api("DELETE", route, 400)
        bench.step = "Complete the stale confirmation and compare the dashboard with the API refusal"
        submit.click()
        reported = feedback(page, re.compile(rf"{title} (was )?deleted", re.I),
                            re.compile(r"has (defined resources|resources defined)|delete them first", re.I))
        check(reported == "error toast", f"The {title.lower()} deletion refusal produced {reported}.")
        check(urlsplit(page.url).path == edit_path, "The dashboard left the editor after refusing deletion")
        bench.api("GET", route)
        bench.api("GET", application)


def test_PRFP_64(bench, page):
    """Explain a project deletion refusal when a resource appears during confirmation."""
    stale_container_delete(bench, page, environment=False)


def test_PRFP_65(bench, page):
    """Explain an environment deletion refusal when a resource appears during confirmation."""
    stale_container_delete(bench, page, environment=True)


def test_PRFP_66(bench, page):
    """Show why a duplicate environment rename failed and preserve the original names."""
    with project_resources(bench) as (path, _):
        _, _, project, _, env = path.split("/")
        route = f"projects/{project}/{env}"
        initial = bench.api("GET", route)["name"]
        taken = name()
        bench.api("POST", f"projects/{project}/environments", 201, {"name": taken})
        bench.api("PATCH", route, 409, {"name": taken})
        visit(bench, page, path + "/edit")
        bench.step = "Try the duplicate name in the environment editor"
        field(page, "Name").fill(taken)
        save(bench, page)
        error = re.compile(r"environment.*already exists|name has already been taken", re.I)
        reported = feedback(page, "Environment updated.", error, field_error=error)
        check(bench.api("GET", route)["name"] == initial, "The dashboard saved the duplicate environment name")
        check(reported in ("error toast", "field error"), f"The duplicate rename produced {reported}.")


def test_PRFP_67(bench, page):
    """See the saved project name in the dashboard after a successful rename."""
    with project_resources(bench) as (environment, _):
        project = environment.split("/")[2]
        route = "projects/" + project
        before, after = name(), name()
        bench.api("PATCH", route, 200, {"name": before})
        visit(bench, page, f"/project/{project}/edit")
        bench.step = "Rename the same project from the dashboard and check its success feedback"
        field(page, "Name").fill(after)
        save(bench, page)
        reported = feedback(page, "Project updated.", re.compile(r"failed|error|could not", re.I))
        check(reported == "success toast", f"The project rename produced {reported}.")
        wait(lambda: bench.api("GET", route)["name"] == after, "the saved project name in the API", 15)
        bench.step = "Find the new project name in the dashboard list"
        visit(bench, page, "/projects")
        shown(page.get_by_text(after, exact=True).filter(visible=True), "the renamed project")
        check(not page.get_by_text(before, exact=True).filter(visible=True).count(),
              "The project index still shows the previous name")
