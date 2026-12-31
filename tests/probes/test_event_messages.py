import json
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import DOCKERFILE, containers, create, encoded, queue
from ..running import IMAGE, database, host, inspect, running
from .test_notifications import BASE, NETWORK, POSTGRES, SERVER, channel, receiver, stored, webhook


def payloads(bodies):
    try:
        rows = [json.loads(body) for body in bodies]
    except (TypeError, ValueError):
        raise CheckFailed("A notification is not valid JSON") from None
    check(all(isinstance(row, dict) for row in rows), "A notification is not an object")
    return rows


def received(bench, path, label, timeout=90):
    bench.step = "Wait for " + label
    rows = wait(lambda: stored(path), label, timeout)
    check(len(rows) == 1, "The channel received more than one notification")
    return payloads(rows)[0]


def event(bench, path, expected, timeout=90):
    row = received(bench, path, "the webhook notification", timeout)
    check(row.get("event") == expected, "The webhook event name differs")
    return row


def discord(bench, setting):
    receiver(bench)
    path = "/" + name()
    channel(bench, "discord", discord_enabled=True, discord_webhook_url=BASE + path,
            **{setting + "_discord_notifications": True})
    return path


def embed(bench, path):
    message = received(bench, path, "the Discord notification")
    embeds = message.get("embeds") or []
    check(len(embeds) == 1, "The Discord embed count differs")
    return embeds[0]


def split_link(value):
    try:
        return urlsplit(value or "")
    except (ValueError, TypeError):
        raise CheckFailed("The notification link is invalid") from None


def check_url(value, path):
    parsed = split_link(value)
    check(parsed.scheme in ("http", "https") and parsed.netloc and parsed.path == path,
          "The notification link does not point to the resource")


def special_name():
    # Coolify removes HTML tags from saved names (HasSafeStringAttribute.php:12).
    return 'Café "blue" & notes ' + name()


def wait_for_deployment(bench, uuid, expected="finished"):
    bench.step = "Wait for the deployment result"

    def terminal():
        status = bench.api("GET", "deployments/" + uuid)["status"]
        if status in ("queued", "in_progress"):
            return False
        check(status == expected, "The deployment reached an unexpected result")
        return True

    wait(terminal, "the deployment result", 150)


def app(bench, **fields):
    host(bench)
    _, uuid, page, _ = create(bench, **fields)
    title = "prem-app-" + name()
    bench.step = "Set the application name"
    bench.api("PATCH", "applications/" + uuid, 200, {"name": title})
    return uuid, page, title


def start_task(bench, route, command, title):
    collection = route + "/scheduled-tasks"
    bench.step = "Create the scheduled task"
    uuid = bench.api("POST", collection, 201,
                     {"name": title, "command": command, "frequency": "@yearly"})["uuid"]
    bench.step = "Execute the scheduled task"
    bench.api("POST", f"{collection}/{uuid}/execute", 200, {})
    return uuid


def backup(bench, **fields):
    title = "prem-db-" + name()
    route, _ = database(bench, "postgresql", POSTGRES, name=title)
    bench.step = "Wait for the running database status"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "a running database", 90)
    bench.step = "Start a manual backup"
    schedule = bench.api("POST", route + "/backups", 201, {
        "frequency": "0 0 * * *", "enabled": False, "backup_now": True, "save_s3": False,
    } | fields)["uuid"]
    return route, title, schedule


def test_PREM_01(bench):
    """Keep the application name and deployment log link on both channels."""
    uuid, page, title = app(bench)
    path = webhook(bench, "deployment_success")
    chat = discord(bench, "deployment_success")
    try:
        deploy_id = queue(bench, uuid)
        wait_for_deployment(bench, deploy_id)
        row = event(bench, path, "deployment_success")
        message = embed(bench, chat)
        bench.step = "Compare the application identity and log links"
        check(row.get("application_name") == title and row.get("application_uuid") == uuid
              and row.get("deployment_uuid") == deploy_id and row.get("success") is True,
              "The successful deployment identity differs")
        check_url(row.get("deployment_url"), page + "/deployment/" + deploy_id)
        fields = {field["name"].lower(): field["value"] for field in message.get("fields", [])}
        check(fields.get("name") == title, "The Discord application name differs")
        check(row["deployment_url"] in fields.get("deployment logs", ""), "The Discord log link differs")
    finally:
        channel(bench, "discord", discord_enabled=False)


def test_PREM_02(bench):
    """Deliver a failed deployment when Discord rejects the notification."""
    uuid, page, title = app(bench, dockerfile=DOCKERFILE + "\nRUN exit 7\n")
    hook = webhook(bench, "deployment_failure")
    local = "11.77.0.11"
    container = name()
    script = SERVER.replace("self.send_response(200)", "self.send_response(503)", 1)
    bench.step = "Start a local receiver that rejects posts"
    docker("run", "-d", "--name", container, "--network", NETWORK, "--ip", local,
           IMAGE, "python", "-c", script)
    reject_url = "http://" + local + ":8000/reject"

    def rejected():
        try:
            return httpx.get(reject_url, timeout=3, trust_env=False).json()
        except (httpx.TransportError, ValueError):
            return None

    try:
        wait(lambda: rejected() is not None, "the rejecting receiver", 45)
        channel(bench, "discord", discord_enabled=True, discord_webhook_url=reject_url,
                deployment_failure_discord_notifications=True)
        deploy_id = queue(bench, uuid)
        wait_for_deployment(bench, deploy_id, "failed")
        row = event(bench, hook, "deployment_failed")
        bench.step = "Confirm the Discord delivery attempt"
        messages = payloads(wait(rejected, "the rejected Discord delivery", 60))
        check(any(title in item.get("value", "") for msg in messages for emb in msg.get("embeds", [])
                  for item in emb.get("fields", [])), "Discord did not receive the failed application name")
        check(row.get("application_name") == title and row.get("deployment_uuid") == deploy_id
              and row.get("success") is False, "The failed deployment identity differs")
        check_url(row.get("deployment_url"), page + "/deployment/" + deploy_id)
        check(len(stored(hook) or []) == 1, "The failed deployment was delivered more than once")
    finally:
        channel(bench, "discord", discord_enabled=False)
        docker("rm", "-f", container)


def test_PREM_03(bench):
    """Keep a cancelled deployment out of the success and failure notifications."""
    uuid, _, _ = app(bench, dockerfile=DOCKERFILE + "\nRUN sleep 60\n")
    other, _, _ = app(bench)
    path = webhook(bench, "deployment_success", "deployment_failure")
    deploy_id = queue(bench, uuid)
    bench.step = "Wait for the deployment to enter progress"
    wait(lambda: bench.api("GET", "deployments/" + deploy_id)["status"] == "in_progress",
         "a deployment in progress", 60)
    bench.step = "Cancel the deployment"
    bench.api("POST", "deployments/" + deploy_id + "/cancel", 200, {})
    wait_for_deployment(bench, deploy_id, "cancelled-by-user")
    next_id = queue(bench, other)
    wait_for_deployment(bench, next_id)

    def after_cancel():
        rows = payloads(stored(path) or [])
        return rows if any(row.get("deployment_uuid") == next_id for row in rows) else None

    bench.step = "Check messages through the next successful deployment"
    rows = wait(after_cancel, "the next deployment notification", 90)
    check(len(rows) == 1 and rows[0].get("event") == "deployment_success",
          "The cancelled deployment emitted a result")


def test_PREM_04(bench):
    """Identify a preview deployment by its pull request and preview address."""
    uuid, page, title = app(bench)
    bench.step = "Set a base domain for the image preview"
    bench.api("PATCH", "applications/" + uuid, 200, {"domains": "http://" + name() + ".example.test"})
    hook = webhook(bench, "deployment_success")
    route = f"applications/{uuid}/previews"
    bench.step = "Deploy the image preview"
    result = bench.api("POST", route, 201, {"pull_request_id": 71, "docker_tag": "1"})
    deploy_id = result["deployment_uuid"]
    wait_for_deployment(bench, deploy_id)
    row = event(bench, hook, "deployment_success")
    bench.step = "Compare the notification with the saved preview"
    preview = bench.api("GET", route + "/71")
    check(row.get("application_name") == title and row.get("application_uuid") == uuid
          and row.get("pull_request_id") == 71 and row.get("deployment_uuid") == deploy_id,
          "The preview identity differs")
    check(row.get("preview_fqdn") and row["preview_fqdn"] == preview.get("domains", preview.get("fqdn")),
          "The preview address differs")
    check_url(row.get("deployment_url"), page + "/deployment/" + deploy_id)


def test_PREM_05(bench):
    """Link the original backup and keep its later import out of backup notifications."""
    hook = webhook(bench, "backup_success")
    chat = discord(bench, "backup_success")
    try:
        route, title, schedule = backup(bench)
        uuid = route.split("/")[-1]
        try:
            row = event(bench, hook, "backup_success", 120)
        except CheckFailed as error:
            if stored(hook):
                raise
            # Tell a failed backup from a lost message. Print only fixed phrases of its reason.
            rows = bench.api("GET", f"{route}/backups/{schedule}/executions")
            rows = (rows["executions"] if isinstance(rows, dict) else rows) or []
            text = " ".join(str(row.get("message") or "") for row in rows).lower()
            reasons = [phrase for phrase in (
                "starting up", "shutting down", "connection refused", "no such file", "is not running", "no such container",
                "does not exist", "authentication failed", "permission denied", "timed out", "timeout", "database is locked",
                "empty or was not created", "terminated", "exit code 143", "exit code 137", "exit code 255") if phrase in text]
            raise CheckFailed(f"{error}. Backup states: {[row['status'] for row in rows]}, reasons: {reasons}, "
                              f"length {len(text)}") from None
        message = embed(bench, chat)
        bench.step = "Check the manual trigger and database link"
        link = split_link(row.get("url"))
        check(link.scheme in ("http", "https") and link.netloc and link.path.endswith("/database/" + uuid),
              "The backup link does not point to the database")
        check(row.get("trigger") == "manual" and row.get("frequency") == "0 0 * * *",
              "The backup trigger or frequency differs")
        check(row.get("database_uuid") == uuid and row.get("database_name") == title
              and row.get("success") is True, "The successful backup identity differs")
        bench.step = "Find the local backup and import it into the fixture database"
        executions = bench.api("GET", f"{route}/backups/{schedule}/executions")
        if isinstance(executions, dict):
            executions = executions.get("executions", [])
        backup_file = next((item["filename"] for item in executions
                            if item.get("status") == "success" and item.get("filename")), None)
        check(backup_file, "The successful backup did not return a file")
        restore = bench.api("POST", route + "/imports", 202, {
            "source": "server", "path": backup_file, "replace_existing": True,
        })

        def finished():
            status = bench.api("GET", f"{route}/imports/{restore['id']}")["status"]
            if status in ("queued", "in_progress"):
                return False
            check(status == "finished", "The fixture import did not finish")
            return True

        bench.step = "Wait for the import and check the backup message count"
        wait(finished, "the database import result", 90)
        check(len(stored(hook) or []) == 1 and len(stored(chat) or []) == 1,
              "The database import emitted an extra backup notification")
    finally:
        channel(bench, "discord", discord_enabled=False)


def test_PREM_06(bench):
    """Keep a failed backup error within the Discord embed field limit."""
    hook = webhook(bench, "backup_failure")
    chat = discord(bench, "backup_failure")
    try:
        route, title, _ = backup(bench, databases_to_backup="missing_" + "x" * 1250)
        row = event(bench, hook, "backup_failed", 120)
        message = embed(bench, chat)
        bench.step = "Check the failure identity and error field length"
        check(row.get("database_name") == title and row.get("database_uuid") == route.split("/")[-1]
              and row.get("success") is False and row.get("trigger") == "manual",
              "The failed backup identity differs")
        check(row.get("error_output"), "The backup failure reason is missing")
        output = next((field["value"] for field in message.get("fields", [])
                       if field["name"].lower() == "output"), "")
        check(0 < len(output) <= 1024, f"The Discord output has {len(output)} characters, the limit is 1024")
    finally:
        channel(bench, "discord", discord_enabled=False)


def check_task_field(actual, expected, label):
    check(isinstance(actual, str) and bool(actual.strip()), label + " is missing")
    prefix = actual.removesuffix("…").removesuffix("...").rstrip()
    check(actual == expected or not expected.startswith(prefix), label + " is cut")
    # Only fixture names are printed. A link can hold the address of the runner.
    check(actual == expected, label + (f" is wrong: {actual[:60]!r}" if label.endswith("name") else " is wrong"))


def check_task_link(value, page, uuid, label):
    check(bool(value), label + " is missing")
    link = split_link(value)
    check(link.scheme in ("http", "https") and bool(link.netloc), label + " is wrong")
    expected = (page + "/tasks/" + uuid).lstrip("/").split("/")
    actual = link.path.lstrip("/").split("/")
    for index, field in ((1, "project"), (3, "environment"), (5, "resource"), (7, "task ID")):
        check_task_field(actual[index] if index < len(actual) else None, expected[index], label + " " + field)
    check(actual == expected, label + " path is wrong")


def test_PREM_07(bench):
    """Link a failed task on Discord and send only the enabled success event to the webhook."""
    app_uuid, page, _, _ = active_application(bench)
    route = "applications/" + app_uuid
    hook = webhook(bench, "scheduled_task_success")
    chat = discord(bench, "scheduled_task_failure")
    try:
        title = special_name()
        uuid = start_task(bench, route, "echo prem-task-error; exit 7", title)
        message = embed(bench, chat)
        bench.step = "Check the failed task identity and link on Discord"
        heading = message.get("title") or ""
        check(bool(heading), "The Discord task failure title is missing")
        check("failed" in heading.lower(), "The Discord task failure title is wrong")
        description = message.get("description") or ""
        _, prefix, detail = description.partition("Scheduled task (")
        check(bool(prefix), "The Discord task name is missing")
        task_name, separator, _ = detail.partition(") failed.")
        check_task_field(task_name, title, "The Discord task name")
        check(bool(separator), "The Discord task failure description is cut")
        link_field = next((field.get("value") for field in message.get("fields", [])
                           if field.get("name") == "Scheduled task"), None)
        check(bool(link_field), "The Discord task link is missing")
        _, opening, link = link_field.partition("](")
        check(bool(opening), "The Discord task link format is wrong")
        check(link.endswith(")"), "The Discord task link is cut")
        check_task_link(link[:-1], page, uuid, "The Discord task link")
        long_title = special_name() + "é" * 185
        other = start_task(bench, route, "true", long_title)
        row = event(bench, hook, "task_success")
        bench.step = "Check the exact long name and success link"
        check(row.get("success") is True, "The successful task status is wrong")
        check_task_field(row.get("task_uuid"), other, "The successful task ID")
        check_task_field(row.get("task_name"), long_title, "The successful task name")
        check_task_field(row.get("application_uuid"), app_uuid, "The successful task resource ID")
        check_task_link(row.get("url"), page, other, "The successful task link")
    finally:
        channel(bench, "discord", discord_enabled=False)


def active_application(bench, restart_limit=None):
    uuid, page, title = app(bench)
    route = "applications/" + uuid
    if restart_limit is not None:
        bench.step = "Set the application restart limit"
        bench.api("PATCH", route, 200, {"max_restart_count": restart_limit})
    wait_for_deployment(bench, queue(bench, uuid))
    bench.step = "Wait for the running application status"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "a running application", 75)
    ids = containers(uuid)
    check(len(ids) == 1, "Expected one application container")
    return uuid, page, title, ids[0]


def test_PREM_08(bench):
    """Report an unexpected container stop with its application link."""
    uuid, page, title, container = active_application(bench)
    hook = webhook(bench, "status_change")
    bench.step = "Stop the fixture container outside Coolify"
    docker("update", "--restart=no", container)
    docker("stop", "-t", "3", container)
    row = event(bench, hook, "status_changed", 180)
    bench.step = "Check the stopped application identity and link"
    check(row.get("resource_name") == title and row.get("resource_uuid") == uuid
          and row.get("status") == "exited", "The stopped resource identity differs")
    check_url(row.get("url"), page)


def restart_event(bench, hook, container):
    bench.step = "Wait for Docker to arm the restart policy"

    def armed():
        row = inspect(container)
        if not row or not row["State"]["Running"]:
            return False
        started = datetime.fromisoformat(row["State"]["StartedAt"].replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - started).total_seconds() >= 10

    wait(armed, "the Docker restart policy", 45)
    bench.step = "Make the fixture exit under its Docker restart policy"
    docker("exec", container, "kill", "-TERM", "1")
    return event(bench, hook, "restart_limit_reached", 150)


def check_restart_event(row, uuid, title, page):
    check(row.get("resource_uuid") == uuid and row.get("resource_name") == title,
          "The restart limit resource identity differs")
    count = row.get("restart_count")
    check(row.get("max_restart_count") == 1 and isinstance(count, int) and count >= 1,
          "The restart count or configured limit differs")
    check_url(row.get("url"), page)


def test_PREM_09(bench):
    """Report the restart limit of a Compose part with its parent project and service link."""
    app_uuid, app_page, app_title, app_container = active_application(bench, restart_limit=1)
    bench.step = "Read the control application's project name"
    app_project = bench.api("GET", "projects/" + app_page.split("/")[2])["name"]
    hook = webhook(bench, restart_limit_reached_webhook_notifications=True)
    try:
        row = restart_event(bench, hook, app_container)
        bench.step = "Verify the ordinary application control"
        check_restart_event(row, app_uuid, app_title, app_page)
        check(bool(row.get("project")), "The application restart limit project name is missing")
        check(row["project"] == app_project, "The application restart limit project name is wrong")
        check_compose_restart_event(bench)
    finally:
        channel(bench, "webhook", restart_limit_reached_webhook_notifications=False)


def check_compose_restart_event(bench):
    server = host(bench)
    project = bench.project()
    project_name = bench.api("GET", "projects/" + project)["name"]
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    compose = f"""services:
  web:
    image: {IMAGE}
    restart: unless-stopped
    environment:
      TEST_MARKER: fixture
"""
    bench.step = "Create the service and set its part restart limit"
    uuid = bench.api("POST", "services", 201, {
        "project_uuid": project, "environment_name": "production", "server_uuid": server,
        "name": name(), "docker_compose_raw": encoded(compose),
    })["uuid"]
    route = "services/" + uuid
    parts = bench.api("GET", route + "/applications")
    part = next((item for item in parts if item.get("name") == "web"), None)
    check(part, "The Compose application part is missing")
    bench.api("PATCH", route + "/applications/" + part["uuid"], 200, {"max_restart_count": 1})
    hook = webhook(bench, restart_limit_reached_webhook_notifications=True)
    bench.step = "Start the service with the configured limit"
    bench.api("POST", route + "/start", 200, {})
    container = running(bench, "web-" + uuid)["Id"]
    row = restart_event(bench, hook, container)
    bench.step = "Verify the Compose part restart limit notification"
    page = f"/project/{project}/environment/{environment}/service/{uuid}"
    check_restart_event(row, part["uuid"], part["name"], page)
    check(bool(row.get("project")), "The Compose part restart limit project name is missing")
    check(row["project"] == project_name, "The Compose part restart limit project name is wrong")


def test_PREM_10(bench):
    """Report the measured disk usage and configured threshold for the server."""
    receiver(bench)
    route = "servers/" + bench.server
    bench.step = "Read the current server disk alert settings"
    original = bench.api("GET", route)
    hook = webhook(bench, server_disk_usage_webhook_notifications=True)
    threshold = "server_disk_usage_notification_threshold"
    frequency = "server_disk_usage_check_frequency"
    settings = original.get("settings") or original
    saved = {key: settings.get(key, original.get(key)) for key in (threshold, frequency)}
    check(all(value is not None for value in saved.values()), "The server disk alert settings are absent")
    bench.step = "Lower the disk threshold for the next real check"
    bench.api("PATCH", route, 201, {threshold: 1, frequency: "* * * * *"})
    try:
        row = event(bench, hook, "high_disk_usage", 150)
        bench.step = "Check the measured disk usage and server link"
        check(row.get("server_uuid") == bench.server and row.get("server_name") == original["name"],
              "The disk alert server identity differs")
        usage = row.get("disk_usage")
        check(row.get("threshold") == 1 and isinstance(usage, int) and 1 < usage <= 100,
              "The disk usage or threshold differs")
        check_url(row.get("url"), "/server/" + bench.server)
    finally:
        bench.step = "Restore the server disk alert settings"
        bench.api("PATCH", route, 201, saved)
        channel(bench, "webhook", server_disk_usage_webhook_notifications=False)
