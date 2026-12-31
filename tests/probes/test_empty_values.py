import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from ..bench import check, name
from ..deployment import create
from ..running import host


DATABASE_FIELDS = {
    "postgresql": ("postgres_password", "postgres_user", "postgres_db"),
    "clickhouse": ("clickhouse_admin_password", "clickhouse_admin_user"),
    "influxdb": ("influxdb_admin_password", "influxdb_admin_token", "influxdb_admin_user",
                 "influxdb_org", "influxdb_bucket"),
    "dragonfly": ("dragonfly_password",),
    "redis": ("redis_password",),
    "keydb": ("keydb_password",),
    "mariadb": ("mariadb_root_password", "mariadb_password", "mariadb_user", "mariadb_database"),
    "mysql": ("mysql_root_password", "mysql_password", "mysql_user", "mysql_database"),
    "mongodb": ("mongo_initdb_root_username", "mongo_initdb_root_password"),
    "sqlite": ("sqlite_databases",),
}


def _probe(bench, failures, method, route, fields, *, baseline=None):
    for field in fields:
        for value in (None, ""):
            bench.step = f"Submit {field} as {'null' if value is None else 'empty text'}"
            response = bench.http.request(method, route, json=(baseline or {}) | {field: value})
            code = response.status_code
            if not (200 <= code < 300 or 400 <= code < 500):
                failures.append((field, code))


def _statuses(failures):
    check(not failures, ", ".join(f"{field} HTTP {code}" for field, code in dict.fromkeys(failures)))


def _private_key():
    with TemporaryDirectory() as folder:
        key = Path(folder) / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key)],
                       check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return key.read_text()


def _project_environment(bench):
    project = "projects/" + bench.project()
    bench.step = "Find the disposable project's environment"
    environment = bench.api("GET", project + "/environments")[0]["uuid"]
    return project, project + "/environments/" + environment


def _application(bench):
    host(bench)
    _, uuid, _, _ = create(bench)
    return "applications/" + uuid


def test_PREV_01(bench):
    """Handle null and empty updates to existing shared variables in all four scopes."""
    project, environment = _project_environment(bench)
    server = "servers/" + host(bench)
    failures = []
    for route in ("team/envs", project + "/envs", environment + "/envs", server + "/envs"):
        bench.step = "Create a shared variable with a nonempty value"
        key = "PROBE_" + name().replace("-", "_").upper()
        saved = bench.api("POST", route, 201, {"key": key, "value": "present"})
        _probe(bench, failures, "PATCH", route + "/" + str(saved["id"]), ("value", "key"))
    _statuses(failures)


def test_PREV_02(bench):
    """Handle null and empty project and environment names on update."""
    project, environment = _project_environment(bench)
    failures = []
    for route in (project, environment):
        _probe(bench, failures, "PATCH", route, ("name",))
    _statuses(failures)


def test_PREV_03(bench):
    """Handle null and empty names and key material on a disposable private key."""
    bench.step = "Create an unattached test key"
    key = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": _private_key()})
    failures = []
    _probe(bench, failures, "PATCH", "security/keys/" + key["uuid"], ("private_key", "name"))
    _statuses(failures)


def test_PREV_04(bench):
    """Handle null and empty values in writable server settings."""
    bench.step = "Find a fixture SSH key and create a server without validation"
    key = bench.api("GET", "security/keys")[0]["uuid"]
    server = bench.api("POST", "servers", 201, {"name": name(), "ip": "192.0.2.201",
                                              "private_key_uuid": key, "instant_validate": False})
    failures = []
    _probe(bench, failures, "PATCH", "servers/" + server["uuid"],
           ("is_build_server", "is_terminal_enabled", "server_timezone", "server_disk_usage_check_frequency",
            "concurrent_builds", "dynamic_timeout", "connection_timeout"))
    _statuses(failures)


def test_PREV_05(bench):
    """Handle null and empty values on a disabled scheduled task."""
    app = _application(bench)
    bench.step = "Save a disabled task without executing it"
    route = app + "/scheduled-tasks"
    task = bench.api("POST", route, 201, {"name": name(), "command": "true", "frequency": "0 1 * * *",
                                         "enabled": False})
    failures = []
    _probe(bench, failures, "PATCH", route + "/" + task["uuid"],
           ("name", "command", "frequency", "timeout", "use_shell", "enabled"))
    _statuses(failures)


def test_PREV_06(bench):
    """Handle null and empty edits to a persistent storage name, mount path and flag."""
    route = _application(bench) + "/storages"
    bench.step = "Add persistent storage to a stopped application"
    saved = bench.api("POST", route, 201, {"type": "persistent", "name": name(), "mount_path": "/empty-value"})
    failures = []
    _probe(bench, failures, "PATCH", route, ("name", "mount_path", "is_preview_suffix_enabled"),
           baseline={"uuid": saved["uuid"], "type": "persistent"})
    _statuses(failures)


def _database_payload(bench):
    return {"project_uuid": bench.project(), "environment_name": "production", "server_uuid": host(bench),
            "instant_deploy": False}


def test_PREV_07(bench):
    """Handle null and empty engine settings when creating stopped databases."""
    baseline = _database_payload(bench)
    failures = []
    for engine, fields in DATABASE_FIELDS.items():
        route = "databases/" + engine
        for field in ("image", *fields):
            _probe(bench, failures, "POST", route, (field,), baseline=baseline | {"name": name()})
    _statuses(failures)


def test_PREV_08(bench):
    """Handle null and empty engine settings when editing stopped databases."""
    baseline = _database_payload(bench)
    failures = []
    for engine, fields in DATABASE_FIELDS.items():
        bench.step = f"Create a stopped {engine} database with its defaults"
        row = bench.api("POST", "databases/" + engine, 201, baseline | {"name": name()})
        _probe(bench, failures, "PATCH", "databases/" + row["uuid"], ("image", *fields))
    _statuses(failures)


def test_PREV_09(bench):
    """Handle null and empty S3 connection fields without contacting the endpoint."""
    bench.step = "Save an S3 configuration without a connection test"
    storage = bench.api("POST", "s3-storages", 201, {
        "name": name(), "endpoint": "http://93.184.216.34:9000", "bucket": "probe-bucket",
        "region": "us-east-1", "key": "probe-key", "secret": "probe-secret",
    })
    failures = []
    _probe(bench, failures, "PATCH", "s3-storages/" + storage["uuid"],
           ("endpoint", "bucket", "region", "key", "secret", "use_path_style_endpoint"))
    _statuses(failures)


def test_PREV_10(bench):
    """Handle null and empty values in notification settings without sending notifications."""
    failures = []
    fields = {
        "email": ("smtp_port", "smtp_timeout", "smtp_encryption", "use_instance_email_settings"),
        "discord": ("discord_ping_text", "discord_ping_enabled"),
        "telegram": ("telegram_chat_id", "telegram_notifications_status_change_thread_id"),
        "pushover": ("pushover_user_key", "pushover_api_token", "pushover_enabled"),
        "webhook": ("webhook_authorization_header", "webhook_enabled"),
    }
    for channel, names in fields.items():
        _probe(bench, failures, "PATCH", "notifications/" + channel, names)
    _statuses(failures)
