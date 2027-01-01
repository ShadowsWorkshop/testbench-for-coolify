"""Check messages sent to the runner's local notification receivers."""

import re
from email import policy
from email.parser import Parser
from html import unescape
from time import sleep

from ..bench import check, docker, name, wait
from ..running import redeploy
from .test_event_messages import active_application, app, check_url, event, payloads, split_link, start_task
from .test_notifications import ADDRESS, BASE, channel, receiver, stored, webhook
from .test_storage_backups import FREQUENCY, _volume_run


def _count(path, expected):
    actual = len(stored(path) or [])
    check(actual == expected, f"Expected {expected} messages, got {actual}")


def _message(path):
    bodies = wait(lambda: stored(path), "a message on the local receiver", 90)
    check(len(bodies) == 1, f"Expected one message, got {len(bodies)}")
    return payloads(bodies)[0]


def test_PRSX_99(bench):
    """Link a successful volume backup to its application."""
    uuid, page, title = app(bench)
    route = "applications/" + uuid
    bench.step = "Start an application with a volume that holds a fixture file"
    mount = "/bench-data"
    bench.api("POST", route + "/storages", 201,
              {"type": "persistent", "name": name(), "mount_path": mount})
    container = redeploy(bench, route)
    docker("exec", container["Id"], "python", "-c",
           "from pathlib import Path; Path('/bench-data/message.txt').write_text('fixture')")
    volumes = bench.api("GET", route + "/storages")["persistent_storages"]
    matches = [row for row in volumes if row["mount_path"] == mount]
    check(len(matches) == 1, f"Expected one volume for the schedule, got {len(matches)}")
    volume = matches[0]["name"]
    path = f"{route}/storages/{matches[0]['uuid']}/backups"
    hook = webhook(bench, "backup_success")
    bench.step = "Save a local volume backup schedule and run it"
    bench.api("PUT", path, 201, {"frequency": FREQUENCY, "enabled": False, "save_s3": False})
    _volume_run(bench, path)
    row = event(bench, hook, "volume_backup_success")
    check(row.get("success") is True and not row.get("upload_failed"), "Expected a successful local backup")
    check(row.get("resource_name") == title, "The message names a different application")
    check(row.get("storage") == "Volume " + volume, "The message names a different volume")
    check(row.get("frequency") == FREQUENCY, "The message shows a different schedule")
    check_url(row.get("url"), page)
    _count(hook, 1)


def _mail_for(*titles):
    parser = Parser(policy=policy.default)
    rows = []
    for body in stored("/mails") or []:
        message = parser.parsestr(body)
        subject = str(message.get("Subject", ""))
        if any(title in subject for title in titles):
            rows.append(message)
    return rows


def test_PRSX_100(bench):
    """Email a failed task with its link and suppress the successful task email."""
    app, page, _, _ = active_application(bench)
    route = "applications/" + app
    hook = webhook(bench, "scheduled_task_success")
    passed, failed = name() + " passed", name() + " failed"
    channel(bench, "email", smtp_enabled=True, resend_enabled=False, use_instance_email_settings=False,
            smtp_host=ADDRESS, smtp_port=2525, smtp_encryption="none", smtp_timeout=30,
            smtp_from_address="bench@example.com", smtp_from_name="Bench",
            scheduled_task_success_email_notifications=False, scheduled_task_failure_email_notifications=True)
    try:
        first = start_task(bench, route, "echo task-one", passed)
        wait(lambda: any(row.get("task_uuid") == first and row.get("success") is True
                         for row in payloads(stored(hook) or [])),
             "the successful task webhook", 90)
        second = start_task(bench, route, "echo task-two; exit 7", failed)
        bench.step = "Read the failed task email"
        rows = wait(lambda: _mail_for(failed), "one email for the failed task", 90)
        check(len(rows) == 1, f"Expected one failed task email, got {len(rows)}")
        check("action required" in str(rows[0]["Subject"]).lower(), "The email subject does not show the failure")
        html = rows[0].get_body(preferencelist=("html",))
        check(html is not None, "The failed task email has no HTML body")
        links = re.findall(r'''href=["']([^"']+)["']''', html.get_content(), re.IGNORECASE)
        matching = [url for url in links if split_link(unescape(url)).path == page + "/tasks/" + second]
        check(bool(matching), "The failed task email has no link to the task")
        check_url(unescape(matching[0]), page + "/tasks/" + second)
        sleep(5)
        counts = len(_mail_for(passed)), len(_mail_for(failed))
        check(counts == (0, 1), f"Expected task email counts (success, failure) (0, 1), got {counts}")
    finally:
        channel(bench, "email", smtp_enabled=False)


def test_PRSX_101(bench):
    """Keep the task name and task link in a Slack-compatible message."""
    app, page, _, _ = active_application(bench)
    receiver(bench)
    path = "/" + name()
    channel(bench, "slack", slack_enabled=True, slack_webhook_url=BASE + path,
            scheduled_task_success_slack_notifications=True)
    try:
        title = 'Café "blue" & plan_* ' + name()
        uuid = start_task(bench, "applications/" + app, "echo task-ready", title)
        bench.step = "Read the task success message at the local chat receiver"
        attached = _message(path).get("attachments") or []
        check(len(attached) == 1, f"Expected one chat attachment, got {len(attached)}")
        check("succeeded" in attached[0].get("title", "").lower(), "The chat message does not show success")
        body = unescape(attached[0].get("text") or "")
        check(f"Scheduled task ({title}) succeeded." in body, "The chat message changed the fixture task name")
        _, marker, url = body.partition("*Task URL:* ")
        check(bool(marker), "The chat message has no task link")
        check_url(url.strip(), page + "/tasks/" + uuid)
        _count(path, 1)
    finally:
        channel(bench, "slack", slack_enabled=False)


def test_PRSX_102(bench):
    """Send cleanup success only to channels with that event enabled."""
    hook = webhook(bench, "docker_cleanup_success")
    server_name = bench.api("GET", "servers/" + bench.server)["name"]
    chat = "/" + name()
    channel(bench, "discord", discord_enabled=True, discord_webhook_url=BASE + chat,
            docker_cleanup_success_discord_notifications=False, docker_cleanup_failure_discord_notifications=True)
    try:
        bench.step = "Run Docker cleanup with Discord success messages switched off"
        bench.api("POST", f"servers/{bench.server}/docker-cleanup/run", 200, {})
        row = event(bench, hook, "docker_cleanup_success", 150)
        check(row.get("success") is True and row.get("server_uuid") == bench.server
              and row.get("server_name") == server_name,
              "The cleanup message does not match the server and result")
        check_url(row.get("url"), "/server/" + bench.server)
        sleep(5)
        _count(hook, 1)
        _count(chat, 0)
    finally:
        channel(bench, "discord", discord_enabled=False)
