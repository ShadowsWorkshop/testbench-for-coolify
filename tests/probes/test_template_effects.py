"""Check user effects of bugs in shipped one-click templates.

PRRT-99 and PRTE-01/02 retain only Langflow's original PostgreSQL section
(templates/compose/langflow.yaml:31–43) in the same Coolify service. This avoids
pulling the Langflow app while keeping the image, credentials, storage and
service-wide actions under test. PHP StopService.php:104–112 removes containers.
PHP RestartService.php:18–24 and StartService.php:58–87,132–148 distinguish
Restart from Pull Latest. Go uses stopping/stopping.go:292–300,
lifecycle/lifecycle.go:124–126 and jobs/deploysvc/start.go:124–155.

PRTE-03 starts the complete Faraday template (templates/compose/faraday.yaml:
9–23,37–54). PHP bootstrap/helpers/parsers.php:3394–3419 and Go
backend/internal/compose/service.go:202–210 preserve the old mount target.

PRTE-04 retains the Swetrix API, Redis and ClickHouse sections of the same
template (templates/compose/swetrix.yaml:98–173). On a failed API readiness
check, one controlled restart enables Redis password authentication and uses an
authenticated Redis probe. PHP app/Actions/Service/StartService.php:29–57,74–87
and Go backend/internal/jobs/deploysvc/start.go:118–155 apply the Compose config.

The storage scan found one additional likely data-path error among the checked
database images: PostHog Elasticsearch uses /var/lib/elasticsearch/data
(templates/compose/posthog.yaml:2048–2059), while the image normally stores data
under /usr/share/elasticsearch/data. Temporal disables Elasticsearch at line
2072, so the template's user impact is unverified. Matches for Argilla, SigNoz
and Traccar differ only by a trailing slash. BookStack uses LinuxServer's
/config mount. SigNoz init-clickhouse and SuperPlane fleet-token are helper
jobs, not database servers. The scan used image-family defaults and explicit
data-path overrides; custom images still need image-specific verification.

The PHP tag and Go branch have no tracked instructions found for adding
Mosquitto's two MQTT proxy entry points. The template supplies the labels at
templates/compose/mosquitto.yaml:46–48 and links to upstream Mosquitto docs.
The stock proxy defines HTTP and HTTPS entry points at PHP
bootstrap/helpers/proxy.php:816–822 and Go backend/internal/proxy/config.go:294–300.

PRTE-05 reads the bundled catalog (PHP and Go docker/production/Dockerfile:197
and :306 respectively) and checks declared volume paths against template mounts.
An unmatched image declaration is a lead. Data paths that the image does not
declare, inherited service sections, and mounts with unresolved variables need
separate checks.

PRTE-06 Drupal PostgreSQL (templates/compose/drupal-with-postgresql.yaml:43–55),
PRTE-07 Cryptgeon Redis (templates/compose/cryptgeon.yaml:32–42) and PRTE-08
OneTimeSecret Redis (templates/compose/onetimesecret.yaml:17,35–45) omit mounts
for their database parts. The probes keep each original database section and
exercise the same service-wide Restart as PRTE-01. The Redis probes check data
saved to disk.

PRTE-09 File Browser creates a user through the running application's API,
then verifies the login after Coolify Restart. templates/compose/filebrowser.yaml:
11,14–32 mounts /database.db and omits the database option from its JSON.
PHP bootstrap/helpers/parsers.php:3394–3419 and Go
backend/internal/compose/service.go:202–210 use the mount target from Compose.
The running process may instead open its database below /database.

Other registry findings reviewed without adding a probe:
Rocket.Chat (rocketchat.yaml:10–14,32–35): stores data in mounted MongoDB; the template does not choose filesystem uploads.
Kimai (kimai.yaml:10–15,25–39): mounts the database and /opt/kimai/var/data; the parent declaration alone is insufficient.
Mosquitto (mosquitto.yaml:17–25,27–44): writes its config and password file to a bind mount; it does not enable message persistence.
Hermes Agent (hermes-agent.yaml:20,33–34): HERMES_HOME is /opt/data and is mounted.
LimeSurvey (limesurvey.yaml:26–31,50–57,68–78): Redis holds sessions; survey data and uploads have mounts.
Gramps Web (gramps-web.yaml:15–28,39–56): Redis holds worker jobs, results and rate limits; trees, media and user data have mounts.
Superset (superset-with-postgresql.yaml:20–54,67–83): metadata is in mounted PostgreSQL; the unmounted SQLite default is for optional examples.
Wiki.js (wikijs.yaml:19–23,32–45): uses PostgreSQL and mounts its data directory.
Jitsi (jitsi.yaml:10–45,49–68): the template does not enable a transcript service or set a transcript output path.
PeerTube (peertube.yaml:18–31,50–69,80–85): app data and databases are mounted; Postfix relays mail, and its unmounted queue would need a separate delivery test.
"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import PurePosixPath
import platform
import re
import secrets
import subprocess
import time

import httpx
import pytest

from ..bench import CheckFailed, check, docker, wait
from ..deployment import encoded
from ..running import inspect
from .test_interrupted_work import _runner, _say
from .test_templates import compose_text, create, location


def _create(bench, template):
    if not bench.php and os.environ.get("DATABASE") == "sqlite":
        pytest.skip("Go/SQLite one-click service creation is covered by #13207")
    _runner()
    return create(bench, location(bench), template)


def _raw(bench, route):
    value = compose_text(bench.api("GET", route).get("docker_compose_raw"))
    check(value, "The original template Compose file is missing")
    return value


def _keep_parts(bench, route, first_part):
    source = _raw(bench, route)
    header = re.search(r"(?m)^services:[ \t]*$", source)
    first = re.search(rf"(?m)^  {re.escape(first_part)}:[ \t]*$", source)
    check(header and first and header.end() < first.start(), "The expected sections changed in the template")
    # Keep every remaining section, including top-level volume declarations.
    bench.api("PATCH", route, 200, {"docker_compose_raw": encoded(source[:header.end()] + "\n" + source[first.start():])})


def _exec(container, *args):
    try:
        return docker("exec", container, *args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _activity(bench, route, reply, timeout=100):
    identifier = reply.get("activity_id")
    check(identifier, "Coolify did not return a deployment activity")

    def complete():
        status = bench.api("GET", f"{route}/activities/{identifier}")["status"]
        return status if status in {"finished", "failed", "error", "cancelled"} else None

    return wait(complete, "the service activity to finish", timeout)


def _postgres_ready(container):
    row = inspect(container)
    return row and row["State"]["Running"] and _exec(
        container, "sh", "-ec", 'pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"') is not None


def _sql(container, statement):
    return _exec(container, "sh", "-ec",
                 'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -XwAtq -v ON_ERROR_STOP=1 '
                 '-U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"', "sh", statement)


def _data_mount(row):
    pgdata = next((entry[7:] for entry in row["Config"]["Env"] if entry.startswith("PGDATA=")), "")
    if not pgdata:
        return None
    mounts = [mount for mount in row["Mounts"] if PurePosixPath(pgdata).is_relative_to(mount["Destination"])]
    if not mounts:
        return None
    return max(mounts, key=lambda mount: len(mount["Destination"])).get("Name")


def _postgres_restart(bench, capsys, action, template="langflow"):
    route = _create(bench, template)
    bench.step = "Keep the original PostgreSQL part and omit the app image"
    _keep_parts(bench, route, "postgres")
    container = "postgres-" + route.split("/")[1]
    bench.step = "Start the service through Coolify"
    start = bench.api("POST", route + "/start", 200, {})
    check(_activity(bench, route, start) == "finished", "Coolify could not start the template database")
    wait(lambda: _postgres_ready(container), "the initial PostgreSQL listener", 45)
    before = inspect(container)
    bench.step = "Write and verify one row in the real template database"
    check(_sql(container, "CREATE TABLE prrt_probe (value text); INSERT INTO prrt_probe VALUES ('preserved');") is not None,
          "The test row could not be written")
    check(_sql(container, "SELECT value FROM prrt_probe") == "preserved", "The initial row is missing")

    if action == "stop/start":
        bench.step = "Stop the service and wait for Coolify to remove the container"
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the saved running status", 45)
        bench.api("POST", route + "/stop", 200, {"docker_cleanup": False})
        wait(lambda: inspect(container) is None and not bench.api("GET", route)["status"].startswith("running"),
             "container removal and a stopped service status", 55)
        bench.step = "Start the same service without touching its volumes"
        reply = bench.api("POST", route + "/start", 200, {})
    else:
        bench.step = "Request " + action + " through the Coolify API"
        suffix = "?latest=true" if action == "pull latest" else ""
        reply = bench.api("POST", route + "/restart" + suffix, 200, {})

    bench.step = "Wait for Coolify to finish the requested lifecycle action"
    check(_activity(bench, route, reply) == "finished", "Coolify did not complete the lifecycle action")
    wait(lambda: _postgres_ready(container), "the returned PostgreSQL listener", 50)
    after = inspect(container)
    bench.step = "Read the saved row from the returned PostgreSQL server"
    exists = _sql(container, "SELECT to_regclass('public.prrt_probe') IS NOT NULL")
    check(exists in {"t", "f"}, "The returned PostgreSQL server did not answer the SQL check")
    value = _sql(container, "SELECT value FROM prrt_probe") if exists == "t" else None
    previous_mount, current_mount = _data_mount(before), _data_mount(after)
    same_volume = previous_mount == current_mount if previous_mount and current_mount else "unknown"
    detail = (f"action={action}, replaced={before['Id'] != after['Id']}, "
              f"same data volume={same_volume}, table present={exists == 't'}, row present={value == 'preserved'}")
    _say(capsys, detail)
    check(value == "preserved", "The row is missing after the Coolify lifecycle action. " + detail)


def test_PRRT_99(bench, capsys):
    """Keep the Langflow database row after Coolify Stop and Start."""
    _postgres_restart(bench, capsys, "stop/start")


def test_PRTE_01(bench, capsys):
    """Keep the Langflow database row after Coolify Restart."""
    _postgres_restart(bench, capsys, "restart")


def test_PRTE_02(bench, capsys):
    """Keep the Langflow database row after Coolify Pull Latest Images."""
    _postgres_restart(bench, capsys, "pull latest")


def test_PRTE_03(bench, capsys):
    """Start the PostgreSQL part of the full Faraday template and check its readiness."""
    route = _create(bench, "faraday")
    container = "postgresql-" + route.split("/")[1]
    bench.step = "Start the full Faraday template using Coolify"
    bench.api("POST", route + "/start", 200, {})
    bench.step = "Read the PostgreSQL startup state and fixed error text"

    def outcome():
        row = inspect(container)
        if not row:
            return None
        state = row["State"]
        if _postgres_ready(container):
            return state["Status"], state["ExitCode"], "ready"
        try:
            logs = docker("logs", "--tail", "60", container, logs=True)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return None
        if state["Status"] in {"exited", "restarting", "dead"}:
            marker = next((phrase for phrase in ("Error: in 18+", "unused mount/volume",
                                                  "there appears to be PostgreSQL data")
                           if phrase in logs), "no known mount error")
            return state["Status"], state["ExitCode"], marker
        return None

    state, exit_code, marker = wait(outcome, "the Faraday PostgreSQL listener or a terminal startup state", 150)
    detail = f"postgres state={state}, exit code={exit_code}, result={marker}"
    _say(capsys, detail)
    check(marker == "ready", "The Faraday database did not start. " + detail)



def _swetrix_health(container):
    # This is the endpoint that the shipped template uses for the API health check.
    response = _exec(container, "node", "-e",
                     "fetch('http://127.0.0.1:5005/ping', {signal: AbortSignal.timeout(2000)})"
                     ".then(r => console.log(r.status)).catch(() => process.exit(1))")
    return response if response and response.isdecimal() else None


def _swetrix_observe(container, timeout):
    try:
        return wait(lambda: _swetrix_health(container) == "200", "the Swetrix API to return HTTP 200", timeout)
    except CheckFailed:
        return False


def _swetrix_auth_log(container):
    try:
        logs = docker("logs", "--tail", "100", container, logs=True).lower()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return False
    return any(marker in logs for marker in ("without any password configured", "no password is set",
                                               "wrongpass", "noauth authentication required"))


def _enable_cache_password(bench, route):
    source = _raw(bench, route)
    start = re.search(r"(?m)^  redis:[ \t]*$", source)
    end = re.search(r"(?m)^  clickhouse:[ \t]*$", source)
    check(start and end and start.end() < end.start(), "The Swetrix cache section changed")
    redis = source[start.end():end.start()]
    check("command:" not in redis and "redis-cli ping | grep PONG" in redis,
          "The template no longer uses the unauthenticated Redis configuration")
    redis = redis.replace("redis-cli ping | grep PONG",
                          'REDISCLI_AUTH="$$REDIS_PASSWORD" redis-cli ping | grep PONG')
    command = '\n    command: ["redis-server", "--requirepass", "${SERVICE_PASSWORD_REDIS}"]'
    bench.api("PATCH", route, 200, {"docker_compose_raw": encoded(
        source[:start.end()] + command + redis + source[end.start():])})


def test_PRTE_04(bench, capsys):
    """Check whether the template Redis login prevents the Swetrix API from answering."""
    route = _create(bench, "swetrix")
    bench.step = "Keep the original Swetrix API, Redis, and ClickHouse parts"
    _keep_parts(bench, route, "swetrix-api")
    uuid = route.split("/")[1]
    api = "swetrix-api-" + uuid
    bench.step = "Start the backend from the unchanged template sections"
    start = bench.api("POST", route + "/start", 200, {})
    status = _activity(bench, route, start, timeout=155)
    bench.step = "Read the real API HTTP reply before changing Redis"
    ready = _swetrix_observe(api, timeout=60 if status == "finished" else 8)
    auth_error = _swetrix_auth_log(api)
    _say(capsys, f"Original template: activity={status}, API HTTP 200={ready}, Redis auth log={auth_error}")
    if ready:
        return

    bench.step = "Configure Redis to accept the password supplied to the API"
    _enable_cache_password(bench, route)
    restart = bench.api("POST", route + "/restart", 200, {})
    status = _activity(bench, route, restart, timeout=100)
    bench.step = "Check that the API can start with Redis authentication enabled"
    fixed = _swetrix_observe(api, timeout=45 if status == "finished" else 8)
    new_auth_error = _swetrix_auth_log(api)
    detail = f"control activity={status}, API HTTP 200={fixed}, Redis auth log={new_auth_error}"
    _say(capsys, detail)
    if not (auth_error and fixed and not new_auth_error):
        pytest.skip("The readiness comparison did not isolate a Redis authentication failure")
    check(False, "The original template API did not answer until Redis accepted its password. " + detail)



# Parse bundled YAML as data. The runner's Ruby standard library supplies YAML
# support without adding a dependency or asking Compose to resolve env files.
_CATALOG_PARTS = r"""
require "base64"
require "json"
require "yaml"

rows = []
unreadable = 0
JSON.parse(STDIN.read).each do |template, entry|
  begin
    document = YAML.safe_load(Base64.strict_decode64(entry.fetch("compose")), aliases: true)
    document.fetch("services").each do |part, config|
      next unless config.is_a?(Hash) && config["image"].is_a?(String)
      mounts = Array(config["volumes"]).map do |mount|
        if mount.is_a?(Hash)
          mount["target"]
        elsif mount.is_a?(String)
          # Colons in a \${VAR:-default} source do not split the mount.
          fields = mount.gsub(/\$\{[^{}]*\}/, "VARIABLE").split(":")
          fields[0].start_with?("/") && fields.length == 1 ? fields[0] : fields[1]
        end
      end
      mounts += Array(config["tmpfs"]).map { |mount| mount.to_s.split(":", 2).first }
      rows << [template, part, config["image"], config["platform"], mounts.compact]
    end
  rescue Psych::Exception, ArgumentError, KeyError, TypeError, NoMethodError
    unreadable += 1
  end
end
puts JSON.generate([rows, unreadable])
"""


def _catalog_parts():
    try:
        catalog = docker("exec", "coolify", "cat", "/var/www/html/templates/service-templates-latest.json")
        parsed = subprocess.run(["ruby", "-e", _CATALOG_PARTS], input=catalog, text=True,
                                capture_output=True, check=True, timeout=25)
        return json.loads(parsed.stdout)
    except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("Could not read the bundled catalog on the runner") from None


_IMAGE_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9./_:@-]*")
_CATALOG_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def _registry_config(reference, deadline):
    if "://" in reference or not _IMAGE_REFERENCE.fullmatch(reference) or time.monotonic() >= deadline:
        return None
    try:
        reply = subprocess.run(
            ["docker", "buildx", "imagetools", "inspect", "--format", "{{json .Image}}", reference],
            capture_output=True, text=True, check=True,
            timeout=max(0.1, min(5, deadline - time.monotonic())),
        )
        result = json.loads(reply.stdout)
        return result if isinstance(result, dict) else None
    except (ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _image_volumes(metadata, target):
    if metadata is None:
        return None
    image = metadata.get(target)
    if not isinstance(image, dict):
        # For a single-platform manifest Buildx returns one image configuration.
        image = metadata
        arch = image.get("architecture")
        os_name = image.get("os")
        if arch and os_name and not target.startswith(f"{os_name}/{arch}"):
            return None
    config = image.get("config")
    if not isinstance(config, dict):
        return None
    volumes = config.get("Volumes") or {}
    return volumes if isinstance(volumes, dict) else None


def test_PRTE_05(bench, capsys):
    """Report declared image volume paths that the one-click templates do not mount."""
    if os.environ.get("CLUSTER") != "php" and os.environ.get("DATABASE") == "sqlite":
        pytest.skip("The Go/PostgreSQL job scans the same bundled Go catalog")
    _runner()
    bench.step = "Read the bundled catalog and request registry image metadata"
    rows, unreadable = _catalog_parts()
    refs = sorted({row[2] for row in rows})
    check(refs, "The bundled catalog contained no image references")
    deadline = time.monotonic() + 205
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = dict(zip(refs, pool.map(lambda ref: _registry_config(ref, deadline), refs)))
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine(), platform.machine())
    unanswered = set()
    unanswered_parts = set()
    findings = set()
    for template, part, image, target, mounts in rows:
        volumes = _image_volumes(results[image], target or f"linux/{arch}")
        if volumes is None:
            unanswered.add(image)
            if _CATALOG_NAME.fullmatch(template) and _CATALOG_NAME.fullmatch(part):
                reference = (image if "://" not in image and _IMAGE_REFERENCE.fullmatch(image)
                             else "<unresolved image reference>")
                unanswered_parts.add((template, part, reference))
            continue
        if (template, part) in {("faraday", "postgresql"), ("langflow", "postgres")}:
            continue  # Confirmed in drafts 262 and 263.
        if not _CATALOG_NAME.fullmatch(template) or not _CATALOG_NAME.fullmatch(part):
            continue
        for path in volumes:
            if re.fullmatch(r"/[A-Za-z0-9_./ -]+", path) and not any(
                    mount.startswith("/") and PurePosixPath(path).is_relative_to(mount) for mount in mounts):
                findings.add((template, part, path))
    for template, part, path in sorted(findings):
        _say(capsys, f"{template}\t{part}\t{path}")
    for template, part, reference in sorted(unanswered_parts):
        _say(capsys, f"No metadata\t{template}\t{part}\t{reference}")
    _say(capsys, f"Images without usable metadata: {len(unanswered)}/{len(refs)}; unreadable templates: {unreadable}")
    check(len(unanswered) < len(refs), "The registry audit received no usable image metadata")


def test_PRTE_06(bench, capsys):
    """Keep a row in Drupal's template PostgreSQL database after Coolify Restart."""
    _postgres_restart(bench, capsys, "restart", template="drupal-with-postgresql")


def _redis_command(container, password, *args):
    try:
        result = subprocess.run(
            ["docker", "exec", "-i", container, "sh", "-ec",
             'IFS="" read -r password; if [ -n "$password" ]; then export REDISCLI_AUTH="$password"; '
             'else unset REDISCLI_AUTH; fi; exec redis-cli --raw "$@"', "sh", *args],
            input=password + "\n", text=True, capture_output=True, check=True, timeout=8,
        )
        return result.stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _redis_restart(bench, capsys, template, password_key=None):
    route = _create(bench, template)
    bench.step = "Keep the original Redis part and omit the app image"
    _keep_parts(bench, route, "redis")
    password = ""
    if password_key:
        rows = bench.api("GET", route + "/envs")
        password = next((row.get("value") for row in rows if row["key"] == password_key), None)
        check(password, "The template did not provide its generated Redis password")
    container = "redis-" + route.split("/")[1]
    bench.step = "Start Redis using the saved service"
    start = bench.api("POST", route + "/start", 200, {})
    check(_activity(bench, route, start, timeout=70) == "finished", "Coolify did not start the template Redis part")
    wait(lambda: _redis_command(container, password, "PING") == "PONG", "the original Redis listener", 30)
    before = inspect(container)
    bench.step = "Write a test key and force Redis to save it to disk"
    check(_redis_command(container, password, "SET", "prte:probe", "present") == "OK", "Redis did not write the test key")
    check(_redis_command(container, password, "SAVE") == "OK", "Redis did not save its data to disk")
    check(_redis_command(container, password, "GET", "prte:probe") == "present", "The initial test key is missing")
    bench.step = "Restart the same service through Coolify"
    restart = bench.api("POST", route + "/restart", 200, {})
    check(_activity(bench, route, restart, timeout=70) == "finished", "Coolify did not complete Restart")
    wait(lambda: _redis_command(container, password, "PING") == "PONG", "Redis to answer after Restart", 30)
    after = inspect(container)
    bench.step = "Read the key after Restart"
    value = _redis_command(container, password, "GET", "prte:probe")
    check(value in {"", "present"}, "Redis did not return a valid result for the key")
    old_volume = next((mount.get("Name") for mount in before["Mounts"] if mount["Destination"] == "/data"), None)
    new_volume = next((mount.get("Name") for mount in after["Mounts"] if mount["Destination"] == "/data"), None)
    same_volume = old_volume == new_volume if old_volume and new_volume else "unknown"
    detail = f"same Redis volume={same_volume}, saved key present={value == 'present'}"
    _say(capsys, detail)
    check(value == "present", "The Redis key saved to disk disappeared after Restart. " + detail)


def test_PRTE_07(bench, capsys):
    """Keep Cryptgeon's saved Redis data after Coolify Restart."""
    _redis_restart(bench, capsys, "cryptgeon")


def test_PRTE_08(bench, capsys):
    """Keep OneTimeSecret's saved Redis data after Coolify Restart."""
    _redis_restart(bench, capsys, "onetimesecret", "SERVICE_PASSWORD_REDIS")



def _filebrowser_container(container, uuid, previous=None):
    row = inspect(container)
    if not row or not row["State"]["Running"] or row["Id"] == previous:
        return None
    address = row["NetworkSettings"]["Networks"].get(uuid, {}).get("IPAddress")
    if not address:
        return None
    try:
        response = httpx.get(f"http://{address}:80/", timeout=2, trust_env=False)
    except httpx.TransportError:
        return None
    return (row, address) if response.status_code in {200, 302, 307} else None


def _filebrowser_login(client, username, password):
    response = client.post("/api/login", json={"username": username, "password": password, "recaptcha": ""})
    return response.status_code, response.text.strip().strip('"') if response.status_code == 200 else None


def _filebrowser_admin(container, client):
    try:
        output = docker("logs", "--tail", "100", container, logs=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        output = ""
    generated = re.findall(r"(?im)(?:randomly generated |initial |admin )?password:\s*(\S+)", output)
    for password in [*reversed(generated), "admin"]:
        _, token = _filebrowser_login(client, "admin", password)
        if token:
            return token, password
    raise CheckFailed("Could not sign in with the File Browser bootstrap account")


def _filebrowser_db(row):
    # A running File Browser holds its Bolt database open. Read only the known
    # candidate paths so no command lines or other open files reach the report.
    path = _exec(row["Id"], "sh", "-ec",
                 'for fd in /proc/[0-9]*/fd/*; do target=$(readlink "$fd") || continue; '
                 'case "$target" in /database.db|/database/*.db) printf "%s" "$target"; exit;; esac; done')
    candidates = [mount for mount in row["Mounts"] if path and PurePosixPath(path).is_relative_to(mount["Destination"])]
    mount = max(candidates, key=lambda item: len(item["Destination"]), default={})
    return path, mount.get("Type", "unknown"), mount.get("Source")


def test_PRTE_09(bench, capsys):
    """Keep the accounts of File Browser after Coolify Restart."""
    route = _create(bench, "filebrowser")
    uuid = route.split("/")[1]
    container = "filebrowser-" + uuid
    bench.step = "Start the unmodified File Browser template"
    start = bench.api("POST", route + "/start", 200, {})
    check(_activity(bench, route, start, timeout=70) == "finished", "Coolify did not start File Browser")
    old, address = wait(lambda: _filebrowser_container(container, uuid), "the original File Browser HTTP listener", 30)

    username = "prte-restart-user"
    password = secrets.token_urlsafe(20)
    bench.step = "Create a user inside File Browser and verify the user's login"
    with httpx.Client(base_url=f"http://{address}:80", trust_env=False, timeout=5) as client:
        token, current = _filebrowser_admin(container, client)
        user = {"username": username, "password": password, "scope": ".", "locale": "en",
                "viewMode": "list", "commands": [], "perm": {"download": True}}
        headers = {"X-Auth": token}
        reply = client.post("/api/users", headers=headers,
                            json={"what": "user", "which": [], "current_password": current, "data": user})
        created = reply.status_code in {200, 201, 204}
        if not created:
            # The password of the first start belongs to the same database.
            username, password = "admin", current
        code, token = _filebrowser_login(client, username, password)
        check(code == 200 and token, "The File Browser account could not log in before Restart")
    old_path, old_type, old_source = _filebrowser_db(old)

    bench.step = "Restart the same service through Coolify"
    restart = bench.api("POST", route + "/restart", 200, {})
    check(_activity(bench, route, restart, timeout=65) == "finished", "Coolify did not complete File Browser Restart")
    new, address = wait(lambda: _filebrowser_container(container, uuid, old["Id"]),
                        "the replacement File Browser HTTP listener", 35)
    bench.step = "Check that the same account can still log in"
    with httpx.Client(base_url=f"http://{address}:80", trust_env=False, timeout=5) as client:
        code, token = _filebrowser_login(client, username, password)
        if not token:
            _filebrowser_admin(container, client)
    path, mount_type, source = _filebrowser_db(new)
    same_source = old_source == source if old_source and source else "unknown"
    detail = (f"account={'new user' if created else 'admin'}, login HTTP={code}, previous database={old_path or 'unknown'} ({old_type}), "
              f"database after restart={path or 'unknown'} ({mount_type}), same mount={same_source}")
    _say(capsys, detail)
    check(code == 200 and token, "The account could not log in after Coolify Restart. " + detail)
