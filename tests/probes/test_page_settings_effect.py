"""Verify that saved settings change delivery, storage and deployment behavior."""
import email
import json
import re
from email.utils import parseaddr

import pytest
from playwright.sync_api import Error as BrowserError, expect

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import DOCKERFILE, create, queue
from ..running import host, inspect
from .test_notifications import ADDRESS, BASE, NETWORK, RECEIVER, SERVER, channel, stored
from .test_page_forms import field, visit
from .test_page_settings import button, dialog, save_bar
from .test_queue import _app, _held, _one_build, _queued
from .test_storage_backups import _database, _finished, _keys, _s3, _valid_storage
from .test_variables_scope import _expect, _key, _location, _ref, _save, _service, _service_start, _shared

NGINX = "nginx:1.29.4-alpine"
PYTHON = "python:3.12.11-alpine3.22"


def _receiver(bench):
    host(bench)
    if inspect(RECEIVER):
        return
    bench.step = "Start the HTTP and SMTP receiver on the runner"
    # Keep only presence and identity of the two synthetic authorization values.
    program = SERVER.replace(
        'http.server.ThreadingHTTPServer(("", 8000), Web).serve_forever()',
        '''
class Receiver(Web):
    def do_POST(self):
        value = self.headers.get("Authorization")
        kind = {None: "absent", "Bench first": "first", "Bench second": "second"}.get(value, "other")
        posts.setdefault("/auth" + self.path, []).append(kind)
        super().do_POST()

http.server.ThreadingHTTPServer(("", 8000), Receiver).serve_forever()
''',
    )
    check(program != SERVER, "The local receiver hook did not match its fixture")
    docker("network", "create", "--internal", "--subnet", "11.77.0.0/24", NETWORK)
    docker("run", "-d", "--name", RECEIVER, "--network", "coolify", PYTHON, "python", "-c", program)
    docker("network", "connect", "--ip", ADDRESS, NETWORK, RECEIVER)
    for container in docker("ps", "--filter", "name=^/coolify", "--format", "{{.Names}}").splitlines():
        docker("network", "connect", NETWORK, container)
    wait(lambda: stored("/ready") is not None, "the local notification receiver", 20)


def _image_app(bench):
    server = host(bench)
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    title = name()
    uuid = bench.api("POST", "applications/dockerimage", 201, {
        "name": title, "project_uuid": project, "environment_uuid": env, "server_uuid": server,
        "docker_registry_image_name": "nginx", "docker_registry_image_tag": NGINX.split(":")[1],
        "ports_exposes": "80", "autogenerate_domain": False, "health_check_enabled": False,
    })["uuid"]
    return uuid


def _deployment(bench, uuid, status="finished"):
    def terminal():
        row = bench.api("GET", f"deployments/{uuid}")
        return row if row["status"] in ("finished", "failed", "cancelled-by-user") else None

    bench.step = "Check the deployment result"
    row = wait(terminal, "a completed deployment", 65)
    check(row["status"] == status, f"The deployment did not reach {status}")


def _task(bench, command="true"):
    if not getattr(bench, "settings_effect_app", None):
        bench.settings_effect_app = _image_app(bench)
        _deployment(bench, queue(bench, bench.settings_effect_app))
    route = f"applications/{bench.settings_effect_app}/scheduled-tasks"
    title = name()
    task = bench.api("POST", route, 201, {
        "name": title, "enabled": False, "command": command, "frequency": "0 0 * * *",
    })["uuid"]
    bench.api("POST", f"{route}/{task}/execute", 200, {})
    return title


def _notice(path, title):
    def matched():
        return next((json.loads(body) for body in stored(path) or [] if title in body), None)

    return wait(matched, "the matching local notification", 25)


def _mail(title):
    def matched():
        for raw in stored("/mails") or []:
            message = email.message_from_string(raw)
            for part in message.walk():
                body = part.get_payload(decode=True)
                if body and title in body.decode("utf-8", "replace"):
                    return message
        return None

    return wait(matched, "the matching local email", 25)


def _instance_mail_token(bench):
    if not bench.php:
        return None
    script = (
        r'$user = App\Models\User::findOrFail(0); '
        'echo $user->createToken("bench-instance-email", ["write:sensitive"], null, 0)->plainTextToken, PHP_EOL;'
    )
    output = docker("exec", "coolify", "php", "artisan", "tinker", "--execute", script)
    tokens = re.findall(r"^\d+\|\S+$", output, re.MULTILINE)
    check(len(tokens) == 1, "The runner did not issue the instance email write token")
    return tokens[0]


def test_PRPF_29(bench):
    """Use the selected instance or team SMTP sender for a real scheduled task message."""
    _receiver(bench)
    smtp = {"smtp_enabled": True, "resend_enabled": False, "smtp_host": ADDRESS,
            "smtp_port": 2525, "smtp_encryption": "none", "smtp_timeout": 10}
    instance = "instance-sink@example.invalid"
    team = "team-sink@example.invalid"
    bearer = _instance_mail_token(bench)
    bench.step = "Save a distinct sender for instance notifications"
    bench.api("PATCH", "settings/email", 200, smtp | {
        "smtp_from_address": "transport@example.invalid", "smtp_from_name": "Transport",
        "notification_from_address": instance, "notification_from_name": "Instance sink",
    }, bearer=bearer)
    try:
        channel(bench, "email", **smtp, smtp_from_address=team, smtp_from_name="Team sink",
                use_instance_email_settings=False, scheduled_task_success_email_notifications=True)
        check(parseaddr(_mail(_task(bench))["From"])[1] == team, "The email did not use the saved team sender")
        channel(bench, "email", use_instance_email_settings=True)
        check(parseaddr(_mail(_task(bench))["From"])[1] == instance,
              "The email did not switch to the saved instance notification sender")
    finally:
        channel(bench, "email", smtp_enabled=False, use_instance_email_settings=False,
                scheduled_task_success_email_notifications=False)
        bench.api("PATCH", "settings/email", 200, {"smtp_enabled": False, "resend_enabled": False}, bearer=bearer)


def test_PRPF_30(bench):
    """Replace and clear the authorization header received by a local webhook."""
    _receiver(bench)
    try:
        for header, expected in (("Bench first", "first"), ("Bench second", "second"), ("", "absent")):
            path = "/" + name()
            channel(bench, "webhook", webhook_enabled=True, webhook_url=BASE + path,
                    webhook_authorization_header=header, scheduled_task_success_webhook_notifications=True)
            _notice(path, _task(bench))
            check(stored("/auth" + path) == [expected], "The webhook did not use the saved authorization setting")
    finally:
        channel(bench, "webhook", webhook_enabled=False, webhook_authorization_header="",
                scheduled_task_success_webhook_notifications=False)


def test_PRPF_31(bench):
    """Use a saved Discord ping for a critical event and omit it when pings are disabled."""
    _receiver(bench)
    try:
        for enabled in (True, False):
            path = "/" + name()
            channel(bench, "discord", discord_enabled=True, discord_webhook_url=BASE + path,
                    discord_ping_enabled=enabled, discord_ping_text="bench-critical",
                    deployment_failure_discord_notifications=True)
            _, app, _, _ = create(bench, dockerfile=DOCKERFILE + "\nRUN exit 21\n")
            title = bench.api("GET", f"applications/{app}")["name"]
            _deployment(bench, queue(bench, app), "failed")
            row = _notice(path, title)
            check(row.get("content") == "bench-critical" if enabled else not row.get("content"),
                  "The Discord delivery did not honor the saved ping switch")
    finally:
        channel(bench, "discord", discord_enabled=False, deployment_failure_discord_notifications=False)


def test_PRPF_32(bench):
    """Deliver a task event to the saved Slack endpoint only while its event is enabled."""
    _receiver(bench)
    slack = "/" + name()
    webhook = "/" + name()
    try:
        channel(bench, "slack", slack_enabled=True, slack_webhook_url=BASE + slack,
                scheduled_task_success_slack_notifications=True)
        channel(bench, "webhook", webhook_enabled=True, webhook_url=BASE + webhook,
                scheduled_task_success_webhook_notifications=True)
        first = _task(bench)
        _notice(slack, first)
        _notice(webhook, first)
        channel(bench, "slack", scheduled_task_success_slack_notifications=False)
        second = _task(bench)
        _notice(webhook, second)
        channel(bench, "slack", scheduled_task_success_slack_notifications=True)
        third = _task(bench)
        _notice(slack, third)
        check(all(second not in body for body in stored(slack) or []),
              "The disabled Slack event reached the local receiver")
    finally:
        channel(bench, "slack", slack_enabled=False, scheduled_task_success_slack_notifications=False)
        channel(bench, "webhook", webhook_enabled=False, scheduled_task_success_webhook_notifications=False)


def test_PRPF_33(bench):
    """Send an existing backup schedule to the new bucket of the same S3 storage."""
    storage, old_bucket = _valid_storage(bench)
    new_bucket = name()
    check(_s3("PUT", "/" + new_bucket).status_code == 200, "MinIO did not create the second bucket")
    database, _ = _database(bench)
    schedule = bench.api("POST", database + "/backups", 201, {
        "frequency": "0 3 * * *", "enabled": False, "save_s3": True,
        "s3_storage_uuid": storage, "disable_local_backup": True,
    })["uuid"]
    bench.step = "Change the stored bucket without editing the backup schedule"
    bench.api("PATCH", "s3-storages/" + storage, 200, {"bucket": new_bucket})
    before_new, before_old = set(_keys(new_bucket)), set(_keys(old_bucket))
    bench.api("PATCH", f"{database}/backups/{schedule}", 200, {"backup_now": True})
    _finished(bench, f"{database}/backups/{schedule}", timeout=45)
    check(len(set(_keys(new_bucket)) - before_new) == 1, "The backup did not reach the new bucket")
    check(set(_keys(old_bucket)) == before_old, "The backup changed objects in the previous bucket")


def test_PRPF_34(bench, page):
    """Apply a changed project variable to the container when the whole service restarts."""
    where, scopes = _location(bench)
    route = _service(bench, where, "web")
    key = _key()
    _shared(bench, scopes["project"], key, "before-restart")
    _save(bench, route, "BENCH_EFFECT", _ref("project", key))
    first = _service_start(bench, route, ("web",))
    _expect(bench, first["web"], BENCH_EFFECT="before-restart")
    visit(bench, page, f"/shared-variables/project/{where['project_uuid']}")
    row = page.locator(f'.env-table-item[data-env-key="{key}"]')
    button(row, "Edit environment variable").click(timeout=5000)
    form = dialog(page, "Edit environment variable")
    value = field(page, "Value", form)
    expect(value).to_have_value("before-restart", timeout=8000)
    value.fill("after-restart", timeout=5000)
    button(form, "Update variable").click(timeout=5000)
    wait(lambda: any(item["key"] == key and item.get("value") == "after-restart"
                     for item in bench.api("GET", scopes["project"] + "/envs")),
         "the project variable saved from the dashboard", 10)
    after = _service_start(bench, route, ("web",), previous=first)
    _expect(bench, after["web"], BENCH_EFFECT="after-restart")


def test_PRPF_35(bench):
    """Deploy an application using the new name of its existing tag."""
    app = _image_app(bench)
    old, new = name(), name()
    tag = bench.api("POST", "tags", 201, {"name": old})["uuid"]
    attached = bench.http.post(f"applications/{app}/tags", json={"tag_name": old})
    check(attached.status_code in (200, 201), "The application tag was not attached")
    bench.api("PATCH", "tags/" + tag, 200, {"name": new})
    bench.step = "Deploy by the old and new names of the saved tag"
    stale = bench.http.post("deploy", json={"tag": old})
    check(stale.status_code in (200, 404), f"The old tag returned HTTP {stale.status_code}")
    check(not any(item.get("resource_uuid") == app for item in stale.json().get("details") or []),
          "The old tag name still deployed the application")
    reply = bench.api("POST", "deploy", 200, {"tag": new})
    rows = [item for item in reply.get("details") or [] if item.get("resource_uuid") == app]
    check(len(rows) == 1, "The renamed tag did not queue its application once")
    _deployment(bench, rows[0]["deployment_uuid"])


def test_PRPF_36(bench):
    """Apply a changed deployment queue limit to the next request while a build runs."""
    host(bench)
    server = "servers/" + bench.server
    original = bench.api("GET", server)["settings"]["deployment_queue_limit"]
    waiting, next_app = _image_app(bench), _image_app(bench)
    try:
        with _one_build(bench) as started:
            bench.api("PATCH", server, 201, {"deployment_queue_limit": 1})
            _held(bench, started, seconds=45)
            _queued(bench, started, waiting)
            bench.step = "Try to deploy with the saved one-slot queue full"
            reply = bench.http.post("deploy", json={"uuid": next_app})
            if reply.status_code == 200:
                started.extend(row["deployment_uuid"] for row in reply.json().get("deployments") or []
                               if row.get("deployment_uuid"))
            check(reply.status_code == 429, f"The full queue returned HTTP {reply.status_code}")
            bench.api("PATCH", server, 201, {"deployment_queue_limit": 2})
            _queued(bench, started, next_app)
    finally:
        bench.api("PATCH", server, 201, {"deployment_queue_limit": original})


def test_PRPF_37(bench, page):
    """Compare the shared variable dialog and developer view in three Go scopes."""
    if bench.php:
        pytest.skip("This case checks the Go shared variable dialog")
    where, scopes = _location(bench)
    project, env, server = (where[key] for key in ("project_uuid", "environment_uuid", "server_uuid"))
    observations = []
    problems = False
    for scope, path in (
        ("team", "/shared-variables/team"),
        ("environment", f"/shared-variables/environments/project/{project}/environment/{env}"),
        ("server", f"/shared-variables/server/{server}"),
    ):
        key = _key()
        _shared(bench, scopes[scope], key, "before")
        visit(bench, page, path)
        bench.step = f"Read dialog editability for the {scope} variable"
        row = page.locator(f'.env-table-item[data-env-key="{key}"]')
        button(row, "Edit environment variable").click(timeout=5000)
        form = dialog(page, "Edit environment variable")
        control = field(page, "Value", form)
        expect(control).to_have_value("before", timeout=8000)
        enabled = control.is_enabled()
        visit(bench, page, path)
        bench.step = f"Change the {scope} variable in Developer view"
        try:
            button(page, "Developer view").click(timeout=5000)
            editor = page.locator('textarea[name="variables"]')
            editor.wait_for(state="visible", timeout=8000)
            check(editor.is_editable(), "editor disabled")
            content = editor.input_value(timeout=5000)
            changed, count = re.subn(rf"^{re.escape(key)}=.*$", f"{key}=after", content, flags=re.MULTILINE)
            check(count == 1, "variable missing from editor")
            editor.fill(changed, timeout=5000)
            save_bar(page)
            wait(lambda: any(item["key"] == key and item.get("value") == "after"
                             for item in bench.api("GET", scopes[scope] + "/envs")),
                 "the value saved from Developer view", 8)
            outcome = "saved"
        except BrowserError:
            outcome = "editor or save unavailable"
        except CheckFailed as error:
            outcome = str(error) if str(error) in ("editor disabled", "variable missing from editor") else "did not save"
        problems |= not enabled or outcome != "saved"
        observations.append(f"{scope}: Value {'enabled' if enabled else 'disabled'}, "
                            f"Developer view {outcome}")
    bench.step = "Compare the shared variable editors"
    check(not problems, ". ".join(observations))
