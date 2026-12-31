import email
import json
import subprocess

import httpx

from ..bench import check, docker, name, wait
from ..deployment import DOCKERFILE, create, deploy
from ..running import IMAGE, application, database, host, inspect, redeploy

# Coolify refuses webhook targets on private addresses, so the receiver also joins a
# network with an address range outside the private ranges. It stays on this Docker host.
NETWORK = "bench-prnt-net"
ADDRESS = "11.77.0.10"
RECEIVER = "bench-prnt-receiver"
BASE = f"http://{ADDRESS}:8000"
POSTGRES = "postgres:15.15-alpine"

SERVER = r'''
import http.server, json, socketserver, threading
posts, mails = {}, []

class Web(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8", "replace")
        posts.setdefault(self.path, []).append(body)
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        data = mails if self.path == "/mails" else posts.get(self.path, [])
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, *args):
        pass

class Mail(socketserver.StreamRequestHandler):
    def reply(self, line):
        self.wfile.write((line + "\r\n").encode())

    def handle(self):
        self.reply("220 sink")
        while True:
            line = self.rfile.readline()
            if not line:
                return
            verb = line.decode("ascii", "replace").strip().upper()
            if verb == "DATA":
                self.reply("354 go")
                rows = []
                while (row := self.rfile.readline()) not in (b".\r\n", b""):
                    rows.append(row[1:] if row.startswith(b".") else row)
                mails.append(b"".join(rows).decode("utf-8", "replace"))
            if verb == "QUIT":
                self.reply("221 bye")
                return
            self.reply("250 ok")

socketserver.ThreadingTCPServer.daemon_threads = True
smtp = socketserver.ThreadingTCPServer(("", 2525), Mail)
threading.Thread(target=smtp.serve_forever, daemon=True).start()
http.server.ThreadingHTTPServer(("", 8000), Web).serve_forever()
'''


def stored(path):
    try:
        return httpx.get(BASE + path, timeout=5, trust_env=False).json()
    except httpx.TransportError:
        return None


def receiver(bench):
    """Start one receiver for the file and connect Coolify to it."""
    host(bench)
    if inspect(RECEIVER):
        return
    bench.step = "Start the notification receiver"
    # Internal: a second gateway can change the default route of the Coolify containers.
    docker("network", "create", "--internal", "--subnet", "11.77.0.0/24", NETWORK)
    docker("run", "-d", "--name", RECEIVER, "--network", "coolify", IMAGE, "python", "-c", SERVER)
    docker("network", "connect", "--ip", ADDRESS, NETWORK, RECEIVER)
    for part in docker("ps", "--filter", "name=^/coolify", "--format", "{{.Names}}").splitlines():
        try:
            docker("network", "connect", NETWORK, part)
        except subprocess.CalledProcessError:
            check(False, "Could not connect a Coolify container to the receiver network")
    wait(lambda: stored("/ready") is not None, "a ready notification receiver", 60)


def channel(bench, kind, **fields):
    bench.step = f"Save the {kind} notification settings"
    bench.api("PATCH", "notifications/" + kind, 200, fields)


def webhook(bench, *events, **extra):
    """Enable the webhook for only the named events, at a new path. Return the path."""
    receiver(bench)
    path = "/" + name()
    every = ("deployment_success", "deployment_failure", "backup_success", "backup_failure",
             "scheduled_task_success", "scheduled_task_failure", "docker_cleanup_success",
             "docker_cleanup_failure", "status_change")
    flags = {f"{event}_webhook_notifications": event in events for event in every}
    channel(bench, "webhook", webhook_enabled=True, webhook_url=BASE + path, **flags, **extra)
    return path


def messages(path, event, **match):
    rows = []
    for body in stored(path) or []:
        try:
            row = json.loads(body)
        except ValueError:
            check(False, "A webhook message is not valid JSON")
        if row.get("event") == event and all(row.get(key) == value for key, value in match.items()):
            rows.append(row)
    return rows


def one(bench, path, event, seconds=90, **match):
    bench.step = f"Wait for the {event} message"
    rows = wait(lambda: messages(path, event, **match), f"a {event} message", seconds)
    check(len(rows) == 1, f"Expected one {event} message")
    return rows[0]


def fixture(bench):
    """Deploy one application for all cases that only need a running container."""
    receiver(bench)
    if not getattr(bench, "prnt_app", None):
        route, _, _ = application(bench)
        bench.prnt_app = route
    return bench.prnt_app


def task(bench, command):
    """Create a scheduled task and run it on demand."""
    route = fixture(bench) + "/scheduled-tasks"
    title = name()
    bench.step = "Create a scheduled task"
    uuid = bench.api("POST", route, 201, dict(name=title, command=command, frequency="@yearly"))["uuid"]
    bench.step = "Run the scheduled task"
    bench.api("POST", f"{route}/{uuid}/execute", 200, {})
    return uuid, title


def test_PRNT_01(bench):
    """Send one webhook message for a successful deployment."""
    route = fixture(bench)
    path = webhook(bench, "deployment_success")
    bench.step = "Deploy the application again"
    redeploy(bench, route)
    row = one(bench, path, "deployment_success", application_uuid=route.split("/")[1])
    check(row.get("success") is True, "Expected a successful status in the message")
    check(row.get("application_name") == bench.api("GET", route)["name"], "Expected the application name")


def test_PRNT_02(bench):
    """Send a failed deployment to the webhook and to Discord."""
    path = webhook(bench, "deployment_failure")
    discord = "/" + name()
    channel(bench, "discord", discord_enabled=True, discord_webhook_url=BASE + discord,
            deployment_failure_discord_notifications=True)
    _, app, _, _ = create(bench, dockerfile=DOCKERFILE + "\nRUN exit 1\n")
    deploy(bench, app, "failed")
    row = one(bench, path, "deployment_failed", application_uuid=app)
    check(row.get("success") is False, "Expected a failed status in the message")
    title = bench.api("GET", "applications/" + app)["name"]
    bench.step = "Wait for the Discord message"
    rows = wait(lambda: stored(discord), "a Discord message", 90)
    check(len(rows) == 1 and title in rows[0], "Expected one Discord message with the application name")
    channel(bench, "discord", discord_enabled=False)


def test_PRNT_03(bench):
    """Keep quotes, markup characters, emoji and line breaks in a task success message."""
    path = webhook(bench, "scheduled_task_success")
    uuid, title = task(bench, """printf '%s\\n%s' 'said "a" & <b> \U0001F680' 'second line'""")
    row = one(bench, path, "task_success", task_uuid=uuid)
    check(row.get("success") is True and row.get("task_name") == title, "Expected the task name and status")
    check(row.get("output", "").strip() == 'said "a" & <b> \U0001F680\nsecond line',
          "Expected the unchanged task output")


def test_PRNT_04(bench):
    """Send one message with the task output when a scheduled task fails."""
    path = webhook(bench, "scheduled_task_failure")
    uuid, title = task(bench, "echo prnt-failure-text; exit 7")
    row = one(bench, path, "task_failed", task_uuid=uuid)
    check(row.get("success") is False and row.get("task_name") == title, "Expected the task name and status")
    check("prnt-failure-text" in row.get("output", ""), "Expected the task output in the failure message")


def test_PRNT_05(bench):
    """Send nothing for a scheduled task event that is switched off."""
    path = webhook(bench, "scheduled_task_failure")
    success, _ = task(bench, "true")
    executions = f"{fixture(bench)}/scheduled-tasks/{success}/executions"
    bench.step = "Wait for the successful task run"
    wait(lambda: any(row["status"] == "success" for row in bench.api("GET", executions)),
         "a successful task run", 90)
    failure, _ = task(bench, "exit 1")
    one(bench, path, "task_failed", task_uuid=failure)
    check(not messages(path, "task_success"), "Received a message for a switched off event")


def test_PRNT_06(bench):
    """Use a changed webhook address for the next message."""
    old = webhook(bench, "scheduled_task_success")
    first, _ = task(bench, "true")
    one(bench, old, "task_success", task_uuid=first)
    new = "/" + name()
    channel(bench, "webhook", webhook_url=BASE + new)
    second, _ = task(bench, "true")
    one(bench, new, "task_success", task_uuid=second)
    check(not messages(old, "task_success", task_uuid=second), "The old address received the next message")


def test_PRNT_07(bench):
    """Keep the address and event choices after a partial settings update."""
    path = webhook(bench, "scheduled_task_success")
    channel(bench, "webhook", webhook_enabled=True)
    bench.step = "Read the settings after the partial update"
    saved = bench.api("GET", "notifications/webhook")
    check(saved.get("scheduled_task_success_webhook_notifications") is True, "The event choice was lost")
    uuid, _ = task(bench, "true")
    one(bench, path, "task_success", task_uuid=uuid)


def test_PRNT_08(bench):
    """Stop webhook messages after the address is cleared."""
    path = webhook(bench, "scheduled_task_success")
    channel(bench, "webhook", webhook_url=None)
    discord = "/" + name()
    channel(bench, "discord", discord_enabled=True, discord_webhook_url=BASE + discord,
            scheduled_task_success_discord_notifications=True)
    task(bench, "true")
    bench.step = "Wait for the Discord message"
    wait(lambda: stored(discord), "a message on the second channel", 90)
    check(not stored(path), "The cleared address received a message")
    channel(bench, "discord", discord_enabled=False)


def accepts_connections(bench, route):
    """Wait for the final PostgreSQL server. The temporary server of the first start does not listen on TCP."""
    bench.step = "Wait for database connections over TCP"

    def ready():
        try:
            return docker("exec", route.split("/")[1], "pg_isready", "-h", "127.0.0.1")
        except subprocess.CalledProcessError:
            return False

    wait(ready, "a database that accepts connections", 90)


def backup(bench, event, **fields):
    path = webhook(bench, "backup_success", "backup_failure")
    route, _ = database(bench, "postgresql", POSTGRES)
    accepts_connections(bench, route)
    bench.step = "Wait for the running database status"
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "a running database", 150)
    bench.step = "Run a local backup on demand"
    data = dict(frequency="0 0 * * *", enabled=False, backup_now=True, save_s3=False) | fields
    bench.api("POST", route + "/backups", 201, data)
    row = one(bench, path, event, 120, database_uuid=route.split("/")[1])
    check(row.get("database_name") == bench.api("GET", route)["name"], "Expected the database resource name")
    return row


def test_PRNT_09(bench):
    """Send one message for a successful database backup."""
    check(backup(bench, "backup_success").get("success") is True, "Expected a successful backup status")


def test_PRNT_10(bench):
    """Send one message with the reason when a database backup fails."""
    row = backup(bench, "backup_failed", databases_to_backup="prnt_missing")
    check(row.get("success") is False, "Expected a failed backup status")
    check(row.get("error_output"), "Expected the failure reason")


def mail(bench, timeout):
    """Email the success of a task that prints markup. Return the decoded subject and HTML."""
    receiver(bench)
    channel(bench, "email", smtp_enabled=True, resend_enabled=False, use_instance_email_settings=False,
            smtp_host=ADDRESS, smtp_port=2525, smtp_encryption="none", smtp_timeout=timeout,
            smtp_from_address="bench@example.com", smtp_from_name="Bench",
            scheduled_task_success_email_notifications=True)
    _, title = task(bench, "echo '<i>prnt</i> & more'")

    def arrived():
        rows = []
        for raw in stored("/mails") or []:
            message = email.message_from_string(raw)
            html = "".join(part.get_payload(decode=True).decode("utf-8", "replace")
                           for part in message.walk() if part.get_content_type() == "text/html")
            if title in html:
                rows.append(html)
        return rows

    bench.step = "Wait for the email"
    rows = wait(arrived, "an email for the scheduled task", 90)
    check(len(rows) == 1, "Expected one email")
    channel(bench, "email", smtp_enabled=False)
    return rows[0]


def test_PRNT_11(bench):
    """Escape markup from task output in the notification email."""
    html = mail(bench, 30)
    check("<i>prnt</i>" not in html, "Task output became markup in the email")
    check("&lt;i&gt;prnt&lt;/i&gt;" in html, "Expected the escaped task output in the email")


def test_PRNT_12(bench):
    """Deliver email when the accepted SMTP timeout is zero."""
    mail(bench, 0)


def test_PRNT_13(bench):
    """Send one message after a manual Docker cleanup."""
    path = webhook(bench, "docker_cleanup_success", "docker_cleanup_failure")
    bench.step = "Run a manual Docker cleanup"
    bench.api("POST", f"servers/{bench.server}/docker-cleanup/run", 200, {})
    row = one(bench, path, "docker_cleanup_success", 150, server_uuid=bench.server)
    check(row.get("success") is True and row.get("server_name") == "localhost",
          "Expected the server name and a successful status")
