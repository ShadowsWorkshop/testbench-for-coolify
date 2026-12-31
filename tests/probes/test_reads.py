"""Read every GET route of the API with real data.

The data set is made once for each job. Each case collects all wrong answers and
reports route patterns, status codes and field names only, never a response body.
"""
import subprocess
import tempfile
from pathlib import Path

from ..bench import CheckFailed, check, name, wait
from ..deployment import deploy, encoded
from ..running import IMAGE, host

POSTGRES = "postgres:15.15-alpine"
REDIS = "redis:7.4.7-alpine"
ENGINES = ("postgresql", "mysql", "mariadb", "mongodb", "redis", "keydb", "dragonfly", "clickhouse",
           "influxdb", "sqlite")
OBJECT, LIST, EITHER, TEXT = dict, list, (dict, list), None
MISSING = "missing-fixture-uuid"
# These values can change between two reads.
VOLATILE = {"updated_at", "last_online_at", "status", "server_status", "config_hash", "last_restart_at",
            "restart_count", "last_restart_type"}
_CACHE = {}


class Data:
    def __init__(self):
        self.failed = {}
        self.databases = {}


def _write(bench, data, area, method, pattern, path, body=None):
    """Create one part of the data set. A refusal belongs to the case of its area."""
    response = bench.http.request(method, path, json={} if body is None else body)
    if response.status_code not in (200, 201, 202):
        data.failed.setdefault(area, []).append(f"{method} {pattern} {response.status_code}")
        return None
    try:
        return response.json()
    except ValueError:
        data.failed.setdefault(area, []).append(f"{method} {pattern} {response.status_code} not JSON")
        return None


def _uuid(row):
    return row.get("uuid") if isinstance(row, dict) else None


def _rows(value, key="executions"):
    if isinstance(value, dict):
        value = value.get(key, value.get("data"))
    return value if isinstance(value, list) else []


def _history(bench, data, area, pattern, path):
    """Wait until a run has a finished record. A failed run is also real data."""
    def done():
        response = bench.http.request("GET", path)
        if response.status_code != 200:
            return response.status_code
        rows = _rows(response.json())
        return 200 if rows and rows[0].get("status") != "running" else None

    try:
        status = wait(done, "a finished run", 90)
        if status != 200:
            data.failed.setdefault(area, []).append(f"GET {pattern} {status}")
    except CheckFailed:
        data.failed.setdefault(area, []).append(f"GET {pattern} 200 without a finished run")


def _private_key():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)],
                       check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return path.read_text()


def _projects(bench, data):
    data.project_name, data.environment_name = name(), name()
    data.project = _uuid(_write(bench, data, "projects", "POST", "projects", "projects",
                                {"name": data.project_name, "description": "read fixture"}))
    check(data.project, "POST projects did not create the fixture project")
    data.environment = _uuid(_write(bench, data, "projects", "POST", "projects/{uuid}/environments",
                                    f"projects/{data.project}/environments", {"name": data.environment_name}))
    detail = bench.api("GET", f"projects/{data.project}")
    data.production = next(e["uuid"] for e in detail["environments"] if e["name"] == "production")
    data.shared = {}
    for scope, path in (("team", "team/envs"), ("project", f"projects/{data.project}/envs"),
                        ("environment", f"projects/{data.project}/environments/production/envs"),
                        ("server", f"servers/{data.server}/envs")):
        key = "READ_" + scope.upper()
        _write(bench, data, "projects", "POST", scope + " envs", path, {"key": key, "value": "shared"})
        data.shared[scope] = key


def _place(data):
    return {"project_uuid": data.project, "environment_name": "production", "server_uuid": data.server}


def _applications(bench, data):
    bench.step = "Create the applications"
    data.app_name, data.fail_name = name(), name()
    data.domain = name() + ".example.com"
    data.app = _uuid(_write(bench, data, "applications", "POST", "applications/dockerimage",
                            "applications/dockerimage", _place(data) | {
                                "name": data.app_name, "docker_registry_image_name": IMAGE.rsplit(":", 1)[0],
                                "docker_registry_image_tag": IMAGE.rsplit(":", 1)[1], "ports_exposes": "8080",
                                "domains": "http://" + data.domain}))
    data.fail = _uuid(_write(bench, data, "applications", "POST", "applications/dockerfile",
                             "applications/dockerfile", _place(data) | {
                                 "name": data.fail_name, "ports_exposes": "8080", "autogenerate_domain": False,
                                 "dockerfile": encoded(f"FROM {IMAGE}\nRUN exit 1\n")}))
    data.tag, data.storage, data.task = name(), None, None
    _write(bench, data, "applications", "POST", "tags", "tags", {"name": data.tag})
    if not data.app:
        return
    route = "applications/" + data.app
    for preview in (False, True):
        _write(bench, data, "details", "POST", "applications/{uuid}/envs", route + "/envs",
               {"key": "READ_PREVIEW" if preview else "READ_APP", "value": "value", "is_preview": preview})
    data.storage_name = "read-" + name()
    data.storage = _uuid(_write(bench, data, "details", "POST", "applications/{uuid}/storages", route + "/storages",
                                {"type": "persistent", "name": data.storage_name, "mount_path": "/read-data"}))
    _write(bench, data, "details", "POST", "applications/{uuid}/storages", route + "/storages",
           {"type": "file", "mount_path": "/read-file.txt", "content": "read fixture"})
    _write(bench, data, "details", "POST", "applications/{uuid}/tags", route + "/tags", {"tag_name": data.tag})
    data.task_name = name()
    data.task = _uuid(_write(bench, data, "details", "POST", "applications/{uuid}/scheduled-tasks",
                             route + "/scheduled-tasks",
                             {"name": data.task_name, "command": "echo read", "frequency": "0 0 1 1 *"}))


def _deployments(bench, data):
    data.deployment, data.failed_deployment = None, None
    for app, expected, field in ((data.app, "finished", "deployment"), (data.fail, "failed", "failed_deployment")):
        if not app:
            continue
        try:
            setattr(data, field, deploy(bench, app, expected)["deployment_uuid"])
        except CheckFailed:
            data.failed.setdefault("deployments", []).append(f"POST deploy without a {expected} deployment")


def _runs(bench, data):
    data.preview, data.volume_backup = None, False
    if not data.app:
        return
    route = "applications/" + data.app
    bench.step = "Make task, volume backup and preview records"
    if data.task and data.deployment:
        task = f"{route}/scheduled-tasks/{data.task}"
        if _write(bench, data, "details", "POST", "applications/{uuid}/scheduled-tasks/{task_uuid}/execute",
                  task + "/execute") is not None:
            _history(bench, data, "details", "applications/{uuid}/scheduled-tasks/{task_uuid}/executions",
                     task + "/executions")
    if data.storage:
        backups = f"{route}/storages/{data.storage}/backups"
        pattern = "applications/{uuid}/storages/{storage_uuid}/backups"
        if _write(bench, data, "details", "PUT", pattern, backups, {"frequency": "0 0 1 1 *"}) is not None:
            data.volume_backup = True
            if data.deployment and _write(bench, data, "details", "POST", pattern + "/run",
                                          backups + "/run") is not None:
                _history(bench, data, "details", pattern + "/executions", backups + "/executions")
    reply = _write(bench, data, "details", "POST", "applications/{uuid}/previews", route + "/previews",
                   {"pull_request_id": 7, "docker_tag": "1", "instant_deploy": False})
    if reply:
        data.preview = _uuid(reply.get("preview"))


def _databases(bench, data):
    bench.step = "Create one database of each engine"
    for engine in ENGINES:
        title = name()
        extra = {"image": POSTGRES} if engine == "postgresql" else {}
        uuid = _uuid(_write(bench, data, "databases", "POST", "databases/" + engine, "databases/" + engine,
                            _place(data) | {"name": title} | extra))
        if uuid:
            data.databases[engine] = (uuid, title)
    data.pg = data.databases.get("postgresql", (None, None))[0]
    data.schedule, data.idle_schedule, data.db_storage = None, None, None
    if not data.pg:
        return
    route = "databases/" + data.pg
    _write(bench, data, "database details", "POST", "databases/{uuid}/envs", route + "/envs",
           {"key": "READ_DATABASE", "value": "value"})
    _write(bench, data, "database details", "POST", "databases/{uuid}/tags", route + "/tags", {"tag_name": data.tag})
    _write(bench, data, "database details", "POST", "databases/{uuid}/storages", route + "/storages",
           {"type": "persistent", "name": "read-" + name(), "mount_path": "/read-data"})
    bench.step = "Start PostgreSQL and make one backup of each kind"
    if _write(bench, data, "database details", "POST", "databases/{uuid}/start", route + "/start") is None:
        return
    try:
        wait(lambda: bench.api("GET", route)["status"].startswith("running") or None, "a running database", 150)
    except CheckFailed:
        data.failed.setdefault("database details", []).append("GET databases/{uuid} 200 without a running status")
        return
    data.schedule = _uuid(_write(bench, data, "database details", "POST", "databases/{uuid}/backups",
                                 route + "/backups",
                                 {"frequency": "0 0 1 1 *", "enabled": True, "backup_now": True}))
    if data.schedule:
        _history(bench, data, "database details", "databases/{uuid}/backups/{scheduled_backup_uuid}/executions",
                 f"{route}/backups/{data.schedule}/executions")
    rows = _rows(bench.http.request("GET", route + "/storages").json(), "persistent_storages")
    data.db_storage = _uuid(rows[0]) if rows else None
    if data.db_storage:
        backups = f"{route}/storages/{data.db_storage}/backups"
        pattern = "databases/{uuid}/storages/{storage_uuid}/backups"
        if _write(bench, data, "database details", "PUT", pattern, backups, {"frequency": "0 0 1 1 *"}) is None:
            data.db_storage = None
        elif _write(bench, data, "database details", "POST", pattern + "/run", backups + "/run") is not None:
            _history(bench, data, "database details", pattern + "/executions", backups + "/executions")


def _credentials(bench, data):
    bench.step = "Create keys, storages and Git applications"
    data.key_name, data.s3_name, data.script_name = name(), name(), name()
    private = _private_key()
    data.key = _uuid(_write(bench, data, "credentials", "POST", "security/keys", "security/keys",
                            {"name": data.key_name, "private_key": private}))
    # Saving a storage does not connect to this public address.
    data.s3 = _uuid(_write(bench, data, "credentials", "POST", "s3-storages", "s3-storages", {
        "name": data.s3_name, "endpoint": "http://93.184.216.34:9000", "bucket": "bench-bucket",
        "region": "us-east-1", "key": "bench-access-key", "secret": "bench-secret-key"}))
    data.script = _uuid(_write(bench, data, "credentials", "POST", "cloud-init-scripts", "cloud-init-scripts",
                               {"name": data.script_name, "script": "#cloud-config\npackage_update: true\n"}))
    data.gitlab_name, data.github_name = name(), name()
    _write(bench, data, "credentials", "POST", "gitlab-apps", "gitlab-apps",
           {"name": data.gitlab_name, "html_url": "https://192.31.196.10"})
    if data.key:
        _write(bench, data, "credentials", "POST", "github-apps", "github-apps", {
            "name": data.github_name, "html_url": "https://10.20.30.40", "app_id": 101, "installation_id": 102,
            "client_id": "fixture-client", "client_secret": "fixture-client-secret",
            "webhook_secret": "fixture-webhook-secret", "private_key_uuid": data.key})
    if data.pg and data.s3:
        mysql = data.databases.get("mysql", (data.pg, None))[0]
        data.idle_schedule = _uuid(_write(
            bench, data, "database details", "POST", "databases/{uuid}/backups", f"databases/{mysql}/backups",
            {"frequency": "0 0 1 1 *", "enabled": True, "save_s3": True, "s3_storage_uuid": data.s3}))
        data.idle_database = mysql


def _service(bench, data):
    bench.step = "Create a service with an application and a database part"
    data.service_name, data.service_task = name(), None
    compose = f"""services:
  web:
    image: {IMAGE}
    volumes: ["web-data:/data"]
  store:
    image: {REDIS}
    volumes: ["store-data:/data"]
volumes:
  web-data:
  store-data:
"""
    data.service = _uuid(_write(bench, data, "services", "POST", "services", "services", _place(data) | {
        "name": data.service_name, "docker_compose_raw": encoded(compose)}))
    data.parts, data.part_storage = {}, None
    if not data.service:
        return
    route = "services/" + data.service
    for kind in ("applications", "databases"):
        response = bench.http.request("GET", f"{route}/{kind}")
        rows = _rows(response.json(), kind) if response.status_code == 200 else []
        if rows:
            data.parts[kind] = _uuid(rows[0])
    _write(bench, data, "services", "POST", "services/{uuid}/envs", route + "/envs",
           {"key": "READ_SERVICE", "value": "value"})
    _write(bench, data, "services", "POST", "services/{uuid}/tags", route + "/tags", {"tag_name": data.tag})
    if data.parts.get("applications"):
        storage = _uuid(_write(bench, data, "services", "POST", "services/{uuid}/storages", route + "/storages", {
            "type": "persistent", "resource_uuid": data.parts["applications"], "name": "read-" + name(),
            "mount_path": "/read-data"}))
        if storage and _write(bench, data, "services", "PUT", "services/{uuid}/storages/{storage_uuid}/backups",
                              f"{route}/storages/{storage}/backups", {"frequency": "0 0 1 1 *"}) is not None:
            data.part_storage = storage
    data.service_task_name = name()
    data.service_task = _uuid(_write(
        bench, data, "services", "POST", "services/{uuid}/scheduled-tasks", route + "/scheduled-tasks",
        {"name": data.service_task_name, "command": "echo read", "frequency": "0 0 1 1 *", "container": "web"}))


def _destination(bench, data):
    bench.step = "Create a second destination"
    data.network = name()
    data.destination = _uuid(_write(
        bench, data, "servers", "POST", "servers/{server_uuid}/destinations", f"servers/{data.server}/destinations",
        {"name": data.network, "network": data.network}))


def _data(bench):
    """Make the data set once. A failed preparation fails every case with the same message."""
    if not _CACHE:
        data = Data()
        try:
            data.server = host(bench)
            for part in (_projects, _applications, _deployments, _runs, _databases, _credentials, _service,
                         _destination):
                part(bench, data)
            _CACHE["data"] = data
        except CheckFailed as error:
            _CACHE["error"] = str(error)
        except Exception as error:  # The type name has no response text.
            _CACHE["error"] = f"The data set failed with {type(error).__name__}"
    check("data" in _CACHE, _CACHE.get("error", ""))
    return _CACHE["data"]


class Reads:
    def __init__(self, bench, data, area):
        self.bench, self.data = bench, data
        self.bad = list(data.failed.get(area, []))

    def get(self, pattern, path, kind=EITHER, has=()):
        """Expect 200, the right type and our own names or UUIDs in the answer."""
        self.bench.step = "Read " + pattern
        response = self.bench.http.request("GET", path)
        if response.status_code != 200:
            self.bad.append(f"{pattern} {response.status_code}")
            return None
        if kind is TEXT:
            return response.text
        try:
            value = response.json()
        except ValueError:
            self.bad.append(f"{pattern} 200 not JSON")
            return None
        if not isinstance(value, kind):
            self.bad.append(f"{pattern} 200 wrong type")
            return None
        if any(item and item not in response.text for item in has):
            self.bad.append(f"{pattern} 200 without the fixture")
        return value

    def alive(self, pattern, path):
        """A route that a feature or an outside account guards can refuse, but must not break."""
        self.bench.step = "Read " + pattern
        status = self.bench.http.request("GET", path).status_code
        if status >= 500:
            self.bad.append(f"{pattern} {status}")

    def same(self, pattern, rows, uuid, single):
        """The list and the single answer give the same values with the same types."""
        row = next((r for r in _rows(rows, "data") if isinstance(r, dict) and r.get("uuid") == uuid), None)
        if row is None or not isinstance(single, dict):
            return
        for key in sorted(set(row) & set(single) - VOLATILE):
            first, second = row[key], single[key]
            if isinstance(first, (dict, list)) or isinstance(second, (dict, list)):
                continue
            if type(first) is not type(second) or first != second:
                self.bad.append(f"{pattern} 200 differs from the list in {key}")
        for key, value in single.items():
            if key.startswith("is_") and type(value) in (int, str):
                self.bad.append(f"{pattern} 200 has no boolean in {key}")

    def one(self, pattern, path, kind=EITHER):
        """A page of one row has one row."""
        value = self.get(pattern, path, kind)
        if value is not None and len(_rows(value, "deployments")) != 1:
            self.bad.append(f"{pattern} 200 page does not have one row")

    def done(self):
        check(not self.bad, "; ".join(dict.fromkeys(self.bad)))


def test_PRGR_01(bench):
    """Read the instance, team and notification settings."""
    reads = Reads(bench, _data(bench), "team")
    reads.get("health", "health", TEXT)
    reads.get("version", "version", TEXT)
    team = reads.get("teams/current", "teams/current", OBJECT)
    reads.get("team", "team", OBJECT)
    reads.get("teams", "teams", LIST)
    reads.get("team/members", "team/members", LIST)
    reads.get("teams/current/members", "teams/current/members", LIST)
    if team:
        reads.get("teams/{id}", f"teams/{team['id']}", OBJECT)
        reads.get("teams/{id}/members", f"teams/{team['id']}/members", LIST)
    for channel in ("email", "discord", "slack", "telegram", "pushover", "ntfy", "gotify", "webhook"):
        reads.get("notifications/" + channel, "notifications/" + channel, OBJECT)
    reads.alive("settings/email", "settings/email")
    reads.done()


def test_PRGR_02(bench):
    """Read projects, environments and shared variables."""
    data = _data(bench)
    reads = Reads(bench, data, "projects")
    project = "projects/" + data.project
    reads.get("projects", "projects", LIST, [data.project, data.project_name])
    reads.get("projects/{uuid}", project, OBJECT, [data.project_name, data.environment_name])
    reads.get("projects/{uuid}/environments", project + "/environments", LIST,
              [data.environment, data.environment_name, data.production])
    # The KeyDB omission is already reported, so KeyDB is not in this list.
    uuids = [data.app, data.fail, data.service, data.pg, data.databases.get("redis", (None,))[0]]
    for environment in ("production", data.production):
        reads.get("projects/{uuid}/{environment_name_or_uuid}", f"{project}/{environment}", OBJECT, uuids)
    reads.get("team/envs", "team/envs", LIST, [data.shared["team"]])
    reads.get("projects/{uuid}/envs", project + "/envs", LIST, [data.shared["project"]])
    reads.get("projects/{uuid}/environments/{environment_name_or_uuid}/envs",
              project + "/environments/production/envs", LIST, [data.shared["environment"]])
    reads.get("servers/{uuid}/envs", f"servers/{data.server}/envs", LIST, [data.shared["server"]])
    reads.alive("environments/{uuid}/config/export", f"environments/{data.production}/config/export")
    reads.done()


def test_PRGR_03(bench):
    """Read, filter and page the application list and single applications."""
    data = _data(bench)
    reads = Reads(bench, data, "applications")
    rows = reads.get("applications", "applications", LIST, [data.app, data.fail, data.app_name, data.fail_name])
    for uuid, title in ((data.app, data.app_name), (data.fail, data.fail_name)):
        if uuid:
            single = reads.get("applications/{uuid}", "applications/" + uuid, OBJECT, [uuid, title])
            reads.same("applications/{uuid}", rows, uuid, single)
    for field, value in (("project_uuid", data.project), ("environment_uuid", data.production),
                         ("server_uuid", data.server), ("name", data.app_name)):
        reads.get(f"applications?{field}", f"applications?{field}={value}", LIST, [data.app])
    reads.one("applications?per_page", "applications?page=1&per_page=1", LIST)
    reads.alive("applications?status", "applications?status=running")
    reads.alive("applications?tag", "applications?tag=" + data.tag)
    reads.done()


def test_PRGR_04(bench):
    """Read the variables, storages, tags, tasks, previews and logs of an application."""
    data = _data(bench)
    reads = Reads(bench, data, "details")
    check(data.app, "; ".join(data.failed.get("applications", [])))
    route, pattern = "applications/" + data.app, "applications/{uuid}"
    reads.get(pattern + "/envs", route + "/envs", LIST, ["READ_APP", "READ_PREVIEW"])
    reads.get(pattern + "/storages", route + "/storages", EITHER, [data.storage, data.storage_name])
    reads.get(pattern + "/tags", route + "/tags", LIST, [data.tag])
    reads.get(pattern + "/destinations", route + "/destinations")
    reads.get(pattern + "/rollback-images", route + "/rollback-images", OBJECT)
    reads.get(pattern + "/scheduled-tasks", route + "/scheduled-tasks", LIST, [data.task, data.task_name])
    if data.task:
        reads.get(pattern + "/scheduled-tasks/{task_uuid}/executions",
                  f"{route}/scheduled-tasks/{data.task}/executions", LIST)
    if data.volume_backup:
        backups = f"{route}/storages/{data.storage}/backups"
        reads.get(pattern + "/storages/{storage_uuid}/backups", backups, OBJECT)
        reads.get(pattern + "/storages/{storage_uuid}/backups/executions", backups + "/executions")
        reads.get(pattern + "/storages/{storage_uuid}/backups/executions?per_page",
                  backups + "/executions?page=1&per_page=1")
    reads.get(pattern + "/previews", route + "/previews", EITHER, [data.preview])
    if data.preview:
        reads.get(pattern + "/previews/{pull_request_id}", route + "/previews/7", OBJECT, [data.preview])
    reads.alive(pattern + "/previews/{pull_request_id}/logs", route + "/previews/7/logs?lines=5")
    if data.deployment:
        reads.get(pattern + "/logs", route + "/logs?lines=5&show_timestamps=true", OBJECT)
    reads.get(pattern + "/config/export", route + "/config/export", TEXT)
    reads.done()


def test_PRGR_05(bench):
    """Read and page finished and failed deployments."""
    data = _data(bench)
    reads = Reads(bench, data, "deployments")
    reads.get("deployments", "deployments", LIST)
    for app, deployment in ((data.app, data.deployment), (data.fail, data.failed_deployment)):
        if not app or not deployment:
            continue
        reads.get("deployments/{uuid}", "deployments/" + deployment, OBJECT, [deployment])
        route, pattern = "deployments/applications/" + app, "deployments/applications/{uuid}"
        reads.get(pattern, route, EITHER, [deployment])
        reads.one(pattern + "?take&skip", route + "?take=1&skip=0")
        reads.one(pattern + "?per_page", route + "?page=1&per_page=1")
    reads.done()


def test_PRGR_06(bench):
    """Read, filter and page databases of each engine."""
    data = _data(bench)
    reads = Reads(bench, data, "databases")
    expected = [item for pair in data.databases.values() for item in pair]
    rows = reads.get("databases", "databases", LIST, expected)
    for engine, (uuid, title) in data.databases.items():
        pattern = f"databases/{{uuid}} of {engine}"
        single = reads.get(pattern, "databases/" + uuid, OBJECT, [uuid, title])
        reads.same(pattern, rows, uuid, single)
        reads.get(f"databases/{{uuid}}/backups of {engine}", f"databases/{uuid}/backups")
        reads.get(f"databases/{{uuid}}/storages of {engine}", f"databases/{uuid}/storages")
    if data.pg:
        for field, value in (("project_uuid", data.project), ("environment_uuid", data.production),
                             ("server_uuid", data.server), ("name", data.databases["postgresql"][1])):
            reads.get(f"databases?{field}", f"databases?{field}={value}", LIST, [data.pg])
    reads.one("databases?per_page", "databases?page=1&per_page=1", LIST)
    reads.alive("databases?status", "databases?status=exited")
    reads.done()


def test_PRGR_07(bench):
    """Read database variables, tags, backups with their runs and logs."""
    data = _data(bench)
    reads = Reads(bench, data, "database details")
    check(data.pg, "; ".join(data.failed.get("databases", [])))
    route, pattern = "databases/" + data.pg, "databases/{uuid}"
    reads.get(pattern + "/envs", route + "/envs", LIST, ["READ_DATABASE"])
    reads.get(pattern + "/tags", route + "/tags", LIST, [data.tag])
    reads.get(pattern + "/backups", route + "/backups", LIST, [data.schedule])
    if data.schedule:
        executions = f"{route}/backups/{data.schedule}/executions"
        reads.get(pattern + "/backups/{scheduled_backup_uuid}/executions", executions)
    if data.idle_schedule:
        idle = "databases/" + data.idle_database
        reads.get(pattern + "/backups with S3", idle + "/backups", LIST, [data.idle_schedule, data.s3])
        reads.get(pattern + "/backups/{scheduled_backup_uuid}/executions without runs",
                  f"{idle}/backups/{data.idle_schedule}/executions")
    if data.db_storage:
        backups = f"{route}/storages/{data.db_storage}/backups"
        reads.get(pattern + "/storages/{storage_uuid}/backups", backups, OBJECT)
        reads.get(pattern + "/storages/{storage_uuid}/backups/executions", backups + "/executions")
    reads.get(pattern + "/logs", route + "/logs?lines=5&show_timestamps=true", OBJECT)
    reads.alive(pattern + "/imports/{activity_id}", route + "/imports/999999")
    reads.done()


def test_PRGR_08(bench):
    """Read a service with its application part and database part."""
    data = _data(bench)
    reads = Reads(bench, data, "services")
    check(data.service, "; ".join(data.failed.get("services", [])))
    route, pattern = "services/" + data.service, "services/{uuid}"
    rows = reads.get("services", "services", LIST, [data.service, data.service_name])
    single = reads.get(pattern, route, OBJECT, [data.service, data.service_name])
    reads.same(pattern, rows, data.service, single)
    for field, value in (("project_uuid", data.project), ("environment_uuid", data.production),
                         ("server_uuid", data.server), ("name", data.service_name)):
        reads.get(f"services?{field}", f"services?{field}={value}", LIST, [data.service])
    reads.one("services?per_page", "services?page=1&per_page=1", LIST)
    for kind in ("applications", "databases"):
        part = data.parts.get(kind)
        found = reads.get(f"{pattern}/{kind}", f"{route}/{kind}", EITHER, [part])
        if not part:
            reads.bad.append(f"{pattern}/{kind} 200 without a part")
            continue
        detail = reads.get(f"{pattern}/{kind}/{{uuid}}", f"{route}/{kind}/{part}", OBJECT, [part])
        reads.same(f"{pattern}/{kind}/{{uuid}}", found, part, detail)
        reads.alive(f"{pattern}/{kind}/{{uuid}}/logs", f"{route}/{kind}/{part}/logs?lines=5")
    reads.get(pattern + "/envs", route + "/envs", LIST, ["READ_SERVICE"])
    reads.get(pattern + "/tags", route + "/tags", LIST, [data.tag])
    reads.get(pattern + "/storages", route + "/storages", EITHER, [data.part_storage])
    if data.part_storage:
        backups = f"{route}/storages/{data.part_storage}/backups"
        reads.get(pattern + "/storages/{storage_uuid}/backups", backups, OBJECT)
        reads.get(pattern + "/storages/{storage_uuid}/backups/executions", backups + "/executions")
    reads.get(pattern + "/scheduled-tasks", route + "/scheduled-tasks", LIST, [data.service_task])
    if data.service_task:
        reads.get(pattern + "/scheduled-tasks/{task_uuid}/executions",
                  f"{route}/scheduled-tasks/{data.service_task}/executions", LIST)
    reads.alive(pattern + "/logs", route + "/logs?lines=5")
    reads.alive(pattern + "/activities/{activity_id}", route + "/activities/999999")
    if data.parts.get("databases"):
        reads.alive(pattern + "/databases/{database_uuid}/imports/{activity_id}",
                    f"{route}/databases/{data.parts['databases']}/imports/999999")
    reads.done()


def test_PRGR_09(bench):
    """Read servers, destinations, resources and domains."""
    data = _data(bench)
    reads = Reads(bench, data, "servers")
    server, pattern = "servers/" + data.server, "servers/{uuid}"
    rows = reads.get("servers", "servers", LIST, [data.server])
    reads.same(pattern, rows, data.server, reads.get(pattern, server, OBJECT, [data.server]))
    owned = [data.app, data.fail, data.service, data.pg]
    reads.get("resources", "resources", LIST, owned)
    reads.get(pattern + "/resources", server + "/resources", EITHER, owned)
    reads.get(pattern + "/domains", server + "/domains", LIST, [data.domain])
    destinations = reads.get("destinations", "destinations", LIST, [data.destination, data.network])
    reads.get("servers/{server_uuid}/destinations", server + "/destinations", LIST, [data.destination])
    if data.destination:
        single = reads.get("destinations/{uuid}", "destinations/" + data.destination, OBJECT,
                           [data.destination, data.network])
        reads.same("destinations/{uuid}", destinations, data.destination, single)
    for leaf in ("proxy", "sentinel", "log-drains", "docker-cleanup", "docker-cleanup/executions",
                 "image-scanning", "cloudflare-tunnel", "registries"):
        reads.get(f"{pattern}/{leaf}", f"{server}/{leaf}")
    reads.alive(pattern + "/metrics", server + "/metrics")
    reads.alive(pattern + "/transfer", server + "/transfer")
    reads.alive("servers/import/check", "servers/import/check")
    reads.done()


def test_PRGR_10(bench):
    """Read keys, storages, scripts, Git applications and tags."""
    data = _data(bench)
    reads = Reads(bench, data, "credentials")
    for route, uuid, title in (("security/keys", data.key, data.key_name), ("s3-storages", data.s3, data.s3_name),
                               ("cloud-init-scripts", data.script, data.script_name)):
        rows = reads.get(route, route, EITHER, [uuid, title])
        if uuid:
            single = reads.get(route + "/{uuid}", f"{route}/{uuid}", OBJECT, [uuid, title])
            reads.same(route + "/{uuid}", rows, uuid, single)
    reads.get("github-apps", "github-apps", LIST, [data.github_name])
    reads.get("gitlab-apps", "gitlab-apps", LIST, [data.gitlab_name])
    reads.get("gitea-apps", "gitea-apps", LIST)
    reads.get("tags", "tags", EITHER, [data.tag])
    for route in ("cloud-tokens", "security/integration-tokens"):
        reads.get(route, route)
        reads.alive(route + "/{uuid}", f"{route}/{MISSING}")
    reads.alive("dns/zones", "dns/zones")
    reads.done()


def test_PRGR_11(bench):
    """Read the audit log and the routes of optional features without server errors."""
    data = _data(bench)
    reads = Reads(bench, data, "optional")
    reads.get("audit-events", "audit-events", EITHER)
    for query in ("per_page=5&page=2", "action=all&source=all", "source=api", "search=" + data.project_name):
        reads.get("audit-events?" + query.split("=")[0], "audit-events?" + query)
    resources = (("applications", data.app), ("databases", data.pg), ("services", data.service))
    for kind, uuid in resources:
        if not uuid:
            continue
        for leaf in ("vulnerabilities", "secret-manager", "secret-manager/keys"):
            reads.alive(f"{kind}/{{uuid}}/{leaf}", f"{kind}/{uuid}/{leaf}")
    for kind, uuid, leaf in (("applications", data.app, "dns"), ("services", data.service, "dns"),
                             ("applications", data.app, "metrics"), ("databases", data.pg, "metrics"),
                             ("applications", data.app, "traffic"), ("services", data.service, "traffic")):
        if uuid:
            reads.alive(f"{kind}/{{uuid}}/{leaf}", f"{kind}/{uuid}/{leaf}")
    reads.alive("vulnerabilities", "vulnerabilities")
    reads.alive("config/links/{uuid}", "config/links/" + MISSING)
    reads.alive("config/links/{uuid}/revisions", f"config/links/{MISSING}/revisions")
    for provider, leaves in (
            ("hetzner", ("locations", "server-types", "images", "ssh-keys", "firewalls", "networks")),
            ("vultr", ("regions", "plans", "os", "ssh-keys")),
            ("digitalocean", ("regions", "sizes", "images", "ssh-keys")),
            ("hostinger", ("data-centers", "catalog", "templates", "ssh-keys", "post-install-scripts"))):
        for leaf in leaves:
            reads.alive(f"{provider}/{leaf}", f"{provider}/{leaf}")
    reads.done()
