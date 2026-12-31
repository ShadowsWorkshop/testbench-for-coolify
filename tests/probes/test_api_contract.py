"""Send every documented optional field to POST and PATCH routes and read it back.

A failure prints only route patterns and field names:
refused (documented but rejected), not saved, changed (another value or type)
and reset (another field lost its value).
"""
import base64
import random
import subprocess
import tempfile
from pathlib import Path

from ..bench import check, name
from ..deployment import encoded
from ..running import IMAGE, host

MISSING = object()


class Send:
    """A request that differs from the value that the read shows."""
    def __init__(self, expected, body=None, value=None):
        self.expected = expected
        self.body = body or {}
        self.value = expected if value is None else value


def _b64(text):
    return Send(text, value=encoded(text))


def _lookup(row, key):
    if not isinstance(row, dict):
        return MISSING
    if key == "domains" or key == "url":
        return row.get("fqdn", MISSING)
    if key == "proxy_type" and isinstance(row.get("proxy"), dict):
        return row["proxy"].get("type", MISSING)
    if key in row:
        return row[key]
    settings = row.get("settings")
    if isinstance(settings, dict):
        if key == "use_build_server":
            key = "is_build_server_enabled"
        return settings.get(key, MISSING)
    return MISSING


def _same(key, got, expected):
    if key == "proxy_type":
        return str(got).lower() == expected
    if isinstance(expected, float):
        return type(got) in (int, float) and got == expected
    if key in ("custom_labels", "dockerfile") and isinstance(got, str):
        if got.strip() == expected.strip():
            return True
        try:
            return base64.b64decode(got, validate=True).decode().strip() == expected.strip()
        except ValueError:
            return False
    return type(got) is type(expected) and got == expected


class Contract:
    def __init__(self, bench):
        self.bench = bench
        self.bad = {}

    def add(self, route, kind, field):
        fields = self.bad.setdefault((route, kind), [])
        if field not in fields:
            fields.append(field)

    def read(self, path, match=None):
        """Read a resource, or the row of a list that has the given value."""
        response = self.bench.http.request("GET", path)
        if response.status_code != 200:
            self.add("GET " + path.split("/")[0], "status", str(response.status_code))
            return None
        value = response.json()
        if match is None:
            return value
        if isinstance(value, dict):
            value = next((value[k] for k in ("persistent_storages", "data") if k in value), [])
        return next((row for row in value if not row.get("is_preview")
                     and match in (row.get("uuid"), row.get("key"), row.get("name"))), None)

    def patch(self, route, path, read, fields, base=None, method="PATCH", keep=False, free=()):
        """Change one field at a time. No change can take away an earlier one."""
        self.bench.step = f"Change each field of {route}"
        saved, sent = {}, dict(base or {})
        for key, item in fields.items():
            item = item if isinstance(item, Send) else Send(item)
            before = read()
            body = sent | item.body | {key: item.value}
            response = self.bench.http.request(method, path, json=body)
            if response.status_code >= 400:
                self.add(f"{method} {route}", "refused", key)
                continue
            if keep:
                sent = body
            after = read()
            got = _lookup(after, key)
            if got is not MISSING and item.expected is not MISSING:
                if not _same(key, got, item.expected):
                    kind = "not saved" if got == _lookup(before, key) else "changed"
                    self.add(f"{method} {route}", kind, key)
            for other in list(saved):
                now = _lookup(after, other)
                if now is MISSING or now == saved[other]:
                    continue
                if other not in free:
                    self.add(f"{method} {route}", "reset", f"{other} by {key}")
                saved[other] = now
            if got is not MISSING:
                saved[key] = got

    def create(self, route, path, required, fields, read):
        """Create with all fields. Remove refused fields, then compare the saved ones."""
        self.bench.step = f"Create with every field of {route}"
        fields = {k: v if isinstance(v, Send) else Send(v) for k, v in fields.items()}
        for _ in range(4):
            body = dict(required)
            for key, item in fields.items():
                body |= item.body | {key: item.value}
            response = self.bench.http.request("POST", path, json=body)
            if response.status_code < 400:
                break
            try:
                errors = [k.split(".")[0] for k in response.json().get("errors", {})]
            except (ValueError, AttributeError, TypeError):
                errors = []
            refused = [k for k in dict.fromkeys(errors) if k in fields]
            if not refused and response.status_code == 422 and len(fields) == 1:
                refused = list(fields)
            if not refused:
                self.add(f"POST {route}", "status", str(response.status_code))
                return None
            for key in refused:
                self.add(f"POST {route}", "refused", key)
                del fields[key]
        else:
            self.add(f"POST {route}", "status", str(response.status_code))
            return None
        made = response.json()
        row = read(made)
        for key, item in fields.items():
            got = _lookup(row, key)
            if got is not MISSING and item.expected is not MISSING and not _same(key, got, item.expected):
                self.add(f"POST {route}", "changed", key)
        return made

    def done(self):
        check(not self.bad, "; ".join(f"{route}: {kind} {', '.join(fields)}"
                                      for (route, kind), fields in self.bad.items()))


def _rows(value, key):
    if isinstance(value, dict):
        value = value.get(key, value.get("data"))
    return value if isinstance(value, list) else []


def _place(bench):
    server = host(bench)
    return {"project_uuid": bench.project(), "environment_name": "production", "server_uuid": server}


def _application(bench, contract):
    made = bench.api("POST", "applications/dockerimage", 201, _place(bench) | {
        "name": name(), "docker_registry_image_name": IMAGE.rsplit(":", 1)[0],
        "docker_registry_image_tag": IMAGE.rsplit(":", 1)[1], "ports_exposes": "8080", "autogenerate_domain": False})
    path = "applications/" + made["uuid"]
    return path, lambda: contract.read(path)


def _edit_application(bench, fields, **options):
    contract = Contract(bench)
    path, read = _application(bench, contract)
    contract.patch("applications/{uuid}", path, read, fields, **options)
    return contract


def _private_key():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)],
                       check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return path.read_text()


def test_PROA_01(bench):
    """Keep every documented source and build field of an application."""
    password = Send(MISSING, {"git_https_username": "proa-user"}, "proa-token")
    _edit_application(bench, {
        "name": name(), "description": "contract text", "git_repository": "https://example.com/proa/repo.git",
        "git_branch": "develop", "git_commit_sha": "abcdef1", "git_https_password": password,
        "ports_exposes": "8081,8082", "docker_registry_image_name": "localhost:5000/proa",
        "docker_registry_image_tag": "proa-2", "install_command": "echo install",
        "build_command": "echo build", "start_command": "echo start", "base_directory": "/base",
        "publish_directory": "/public", "dockerfile_location": "/docker/Dockerfile",
        "dockerfile_target_build": "runner", "docker_compose_location": "/docker/compose.yaml",
        "docker_compose_custom_start_command": "docker compose up -d",
        "docker_compose_custom_build_command": "docker compose build", "watch_paths": "src/**",
        "preview_url_template": "{{pr_id}}-proa.{{domain}}", "pre_deployment_command": "echo before",
        "pre_deployment_command_container": "web", "post_deployment_command": "echo after",
        "post_deployment_command_container": "worker",
    }).done()


def test_PROA_02(bench):
    """Keep every documented health check field of an application."""
    _edit_application(bench, {
        "health_check_path": "/ready", "health_check_port": "8081", "health_check_host": "127.0.0.1",
        "health_check_method": "HEAD", "health_check_return_code": 204, "health_check_scheme": "https",
        "health_check_response_text": "fine", "health_check_interval": 17, "health_check_timeout": 13,
        "health_check_retries": 7, "health_check_start_period": 23, "health_check_enabled": False,
    }).done()


def test_PROA_03(bench):
    """Keep every documented resource, container and replica field of an application."""
    contract = _edit_application(bench, {
        "limits_memory": "512m", "limits_memory_swap": "768m", "limits_memory_swappiness": 30,
        "limits_memory_reservation": "128m", "limits_cpus": "1.5", "limits_cpuset": "0",
        "limits_cpu_shares": 512, "ports_mappings": "18931:8080", "custom_docker_run_options": "--cap-add=NET_ADMIN",
        "custom_docker_build_options": "--pull", "max_restart_count": 4, "stop_grace_period": 45,
        "rolling_update_drain_seconds": 7, "docker_images_to_keep": 5, "is_gpu_enabled": True,
        "gpu_driver": "proa", "gpu_count": "2", "gpu_device_ids": "0,1", "gpu_options": "capability=compute",
        "is_consistent_container_name_enabled": True, "custom_internal_name": name(),
        "custom_container_name_prefix": name(),
    })
    path, read = _application(bench, contract)
    contract.patch("applications/{uuid}", path, read, {
        "replicas": 2, "is_sticky_session_enabled": True,
        "sticky_session_cookie_name": "proa_cookie", "sticky_session_max_age": 3600})
    contract.done()


def test_PROA_04(bench):
    """Keep every documented switch of an application."""
    off = ("is_auto_deploy_enabled", "is_force_https_enabled", "is_git_submodules_enabled", "is_git_lfs_enabled",
           "is_git_shallow_clone_enabled", "is_env_sorting_enabled", "include_coolify_default_variables",
           "inject_build_args_to_dockerfile", "is_gzip_enabled", "is_stripprefix_enabled",
           "is_permanent_redirect_enabled", "is_container_label_escape_enabled")
    on = ("is_static", "is_spa", "is_preview_deployments_enabled", "use_build_secrets",
          "is_auto_cancel_queued_deployments_enabled", "is_auto_cancel_building_deployments_enabled",
          "disable_build_cache", "include_source_commit_in_build", "include_network_hosts_in_build",
          "redact_all_env_values_in_logs", "is_pr_deployments_public_enabled",
          "is_pr_deployments_public_approval_required", "use_production_values_in_previews",
          "connect_to_docker_network", "is_preserve_repository_enabled",
          "is_image_scan_enabled")
    contract = Contract(bench)
    path, read = _application(bench, contract)
    current = read()
    values = {}
    for key in (*on, *off):
        now = _lookup(current, key)
        values[key] = (not now) if type(now) is bool else key in on
    # Static sites must be on before the single-page application setting.
    contract.patch("applications/{uuid}", path, read, values)
    contract.done()


def test_PROA_05(bench):
    """Keep every documented domain, proxy, login and webhook field of an application."""
    domain = f"http://{name()}.example.com"
    secret = name() + name()
    login = {"http_basic_auth_username": "proa", "http_basic_auth_password": "proa-password-1"}
    _edit_application(bench, {
        "is_container_label_readonly_enabled": False, "domains": domain, "redirect": "non-www",
        "ip_allowlist": "10.0.0.0/8", "traefik_certificate_resolver": "proaresolver",
        "http_basic_auth_username": "proa", "http_basic_auth_password": "proa-password-1",
        "is_http_basic_auth_enabled": Send(True, login),
        "http_basic_auth_bcrypt_cost": 11, "http_basic_auth_argon2id_memory_cost": 16384,
        "http_basic_auth_argon2id_time_cost": 3, "manual_webhook_secret_github": secret,
        "manual_webhook_secret_gitlab": secret, "manual_webhook_secret_bitbucket": secret,
        "manual_webhook_secret_gitea": secret, "custom_labels": _b64("proa.label=kept"),
        "build_pack": "static",
    }, free=("ports_exposes",)).done()


def test_PROA_06(bench):
    """Keep every optional field sent when an application is created."""
    contract = Contract(bench)
    place = _place(bench)
    fields = {
        "description": "created text", "is_force_https_enabled": False,
        "health_check_path": "/created", "health_check_interval": 19, "limits_memory": "256m",
        "limits_cpu_shares": 700, "max_restart_count": 3, "docker_images_to_keep": 4,
        "redirect": "www", "custom_docker_run_options": "--cap-add=NET_ADMIN",
        "post_deployment_command": "echo created", "is_http_basic_auth_enabled": True,
        "http_basic_auth_username": "proa", "http_basic_auth_password": "proa-password-1",
        "tags": Send(MISSING, value=[name()]),
    }
    read = lambda made: contract.read("applications/" + made["uuid"])
    common = place | {"ports_exposes": "8080", "autogenerate_domain": False}
    contract.create("applications/dockerimage", "applications/dockerimage", common | {
        "docker_registry_image_name": IMAGE.rsplit(":", 1)[0],
        "docker_registry_image_tag": IMAGE.rsplit(":", 1)[1]}, fields | {"name": name()}, read)
    contract.create("applications/dockerfile", "applications/dockerfile",
                    common | {"dockerfile": encoded(f"FROM {IMAGE}\n")}, fields | {"name": name()}, read)
    contract.done()


LIMITS = {"limits_memory": "512m", "limits_memory_swap": "768m", "limits_memory_swappiness": 30,
          "limits_memory_reservation": "128m", "limits_cpus": "1.5", "limits_cpuset": "0", "limits_cpu_shares": 512}
CHECKS = {"health_check_interval": 17, "health_check_timeout": 13, "health_check_retries": 7,
          "health_check_start_period": 23, "health_check_enabled": False}
ENGINES = {
    "postgresql": ("postgres:15.15-alpine", ("postgres_user", "postgres_password", "postgres_db",
                                             "postgres_initdb_args", "postgres_host_auth_method")),
    "mysql": ("mysql:8.4.7", ("mysql_root_password", "mysql_password", "mysql_user", "mysql_database")),
    "mariadb": ("mariadb:11.8.5", ("mariadb_root_password", "mariadb_password", "mariadb_user", "mariadb_database")),
    "mongodb": ("mongo:8.0.17", ("mongo_initdb_root_username", "mongo_initdb_root_password",
                                 "mongo_initdb_database")),
    "redis": ("redis:7.4.7-alpine", ("redis_password",)),
    "keydb": ("eqalpha/keydb:x86_64_v6.3.4", ("keydb_password",)),
    "dragonfly": ("docker.dragonflydb.io/dragonflydb/dragonfly:v1.35.1", ("dragonfly_password",)),
    "clickhouse": ("clickhouse/clickhouse-server:25.11", ("clickhouse_admin_user", "clickhouse_admin_password")),
    "influxdb": ("influxdb:2.7.12", ("influxdb_admin_user", "influxdb_admin_password", "influxdb_admin_token",
                                     "influxdb_org", "influxdb_bucket")),
    "sqlite": (None, ("sqlite_databases",)),
}
SPECIAL = {"postgres_initdb_args": "--data-checksums", "postgres_host_auth_method": "md5",
           "sqlite_databases": "proa.db"}


def _credentials(keys):
    return {key: SPECIAL.get(key, "proaSecret123456" if key.endswith(("password", "token")) else "proa_value")
            for key in keys}


def _make_database(bench, contract, place, engine, fields):
    return contract.create(f"databases/{engine}", "databases/" + engine, place, fields,
                           lambda made: contract.read("databases/" + made["uuid"]))


def test_PROA_07(bench):
    """Keep the documented general fields of each database engine."""
    contract = Contract(bench)
    place = _place(bench)
    for engine, (image, _) in ENGINES.items():
        made = bench.http.request("POST", "databases/" + engine, json=place | {"name": name()})
        if made.status_code != 201:
            contract.add(f"POST databases/{engine}", "status", str(made.status_code))
            continue
        path = "databases/" + made.json()["uuid"]
        fields = {"name": name(), "description": "contract text"} | LIMITS | CHECKS | {
            "redact_all_env_values_in_logs": True, "include_coolify_default_variables": False}
        if image:
            fields["image"] = image
            fields["public_port"] = random.randint(20000, 40000)
            fields["public_port_timeout"] = 777
        contract.patch(f"databases/{{uuid}} of {engine}", path, lambda: contract.read(path), fields)
    contract.done()


def test_PROA_08(bench):
    """Keep the documented credentials of each database engine on create and update."""
    contract = Contract(bench)
    place = _place(bench)
    for engine, (_, keys) in ENGINES.items():
        fields = {"name": name(), "description": "created text"} | LIMITS | _credentials(keys)
        if engine == "mongodb":  # The create route does not list these two.
            del fields["mongo_initdb_root_password"], fields["mongo_initdb_database"]
        _make_database(bench, contract, place, engine, fields)
        made = bench.http.request("POST", "databases/" + engine, json=place | {"name": name()})
        if made.status_code != 201:
            contract.add(f"POST databases/{engine}", "status", str(made.status_code))
            continue
        path = "databases/" + made.json()["uuid"]
        contract.patch(f"databases/{{uuid}} of {engine}", path, lambda: contract.read(path), _credentials(keys))
    contract.done()


def test_PROA_09(bench):
    """Keep every documented field of a service and its two parts."""
    contract = Contract(bench)
    domain = name() + ".example.com"
    compose = f"services:\n  web:\n    image: {IMAGE}\n  store:\n    image: redis:7.4.7-alpine\n"
    made = contract.create("services", "services", _place(bench) | {"docker_compose_raw": encoded(compose)}, {
        "name": name(), "description": "created text", "connect_to_docker_network": True,
        "is_container_label_escape_enabled": False, "redact_all_env_values_in_logs": True,
    }, lambda row: contract.read("services/" + row["uuid"]))
    if made:
        path = "services/" + made["uuid"]
        contract.patch("services/{uuid}", path, lambda: contract.read(path), {
            "name": name(), "description": "changed text", "connect_to_docker_network": False,
            "is_container_label_escape_enabled": True, "redact_all_env_values_in_logs": False,
            "include_coolify_default_variables": False})
        parts = {
            "applications": {"url": f"http://{domain},http://www.{domain}", "human_name": "Web part",
                             "description": "part text", "image": "localhost:5000/testbench:proa",
                             "exclude_from_status": True, "is_stripprefix_enabled": False,
                             "is_force_https_enabled": False, "is_permanent_redirect_enabled": False,
                             "redirect": "www", "max_restart_count": 4,
                             "traefik_certificate_resolver": "proaresolver"},
            "databases": {"human_name": "Store part", "description": "part text", "image": "redis:7.4.6-alpine",
                          "exclude_from_status": True, "public_port": random.randint(20000, 40000),
                          "public_port_timeout": 777},
        }
        for kind, fields in parts.items():
            rows = contract.read(f"{path}/{kind}") or []
            if not rows:
                contract.add(f"GET services/{{uuid}}/{kind}", "status", "empty")
                continue
            part = f"{path}/{kind}/{rows[0]['uuid']}"
            contract.patch(f"services/{{uuid}}/{kind}/{{uuid}}", part, lambda: contract.read(part), fields)
    contract.done()


def test_PROA_10(bench):
    """Keep every documented field of projects, environments, private keys and S3 storages."""
    contract = Contract(bench)
    host(bench)
    made = contract.create("projects", "projects", {}, {"name": name(), "description": "created text"},
                           lambda row: contract.read("projects/" + row["uuid"]))
    if made:
        path = "projects/" + made["uuid"]
        contract.patch("projects/{uuid}", path, lambda: contract.read(path),
                       {"name": name(), "description": "changed text"})
        title = name()
        contract.create("projects/{uuid}/environments", path + "/environments", {}, {"name": title},
                        lambda row: contract.read(path + "/environments", row["uuid"]))
        renamed = name()
        response = bench.http.request("PATCH", f"{path}/environments/{title}",
                                      json={"name": renamed, "description": "changed text"})
        row = contract.read(path + "/environments", renamed) if response.status_code < 400 else None
        if response.status_code >= 400:
            contract.add("PATCH projects/{uuid}/environments/{name}", "status", str(response.status_code))
        elif not row or row.get("description", "changed text") != "changed text":
            contract.add("PATCH projects/{uuid}/environments/{name}", "not saved", "name or description")
    key = contract.create("security/keys", "security/keys", {"private_key": _private_key()},
                          {"name": name(), "description": "created text"},
                          lambda row: contract.read("security/keys/" + row["uuid"]))
    if key:
        path = "security/keys/" + key["uuid"]
        contract.patch("security/keys/{uuid}", path, lambda: contract.read(path),
                       {"name": name(), "description": "changed text"})
    # Public addresses: saving a storage does not connect to them.
    storage = contract.create("s3-storages", "s3-storages", {
        "endpoint": "http://93.184.216.34:9000", "bucket": "proa-bucket", "key": "proa-key",
        "secret": "proa-secret"}, {"name": name(), "description": "created text", "region": "eu-west-1",
                                   "use_path_style_endpoint": False, "skip_tls_verification": True},
        lambda row: contract.read("s3-storages/" + row["uuid"]))
    if storage:
        path = "s3-storages/" + storage["uuid"]
        contract.patch("s3-storages/{uuid}", path, lambda: contract.read(path), {
            "name": name(), "description": "changed text", "region": "us-west-2", "use_path_style_endpoint": True,
            "skip_tls_verification": False, "endpoint": "http://93.184.216.34:9001", "bucket": "proa-other",
            "key": "proa-key-2", "secret": "proa-secret-2"})
    contract.done()


def _variables(contract, route, path, flags, identifier=False):
    """Create a variable with every flag, then change one field at a time."""
    key = "PROA_" + name()[-8:].upper()
    start = {"value": "first"} | {flag: flag != "is_shown_once" for flag in flags}
    if "comment" in flags:
        start["comment"] = "first text"
    if not contract.create(route, path, {"key": key}, start, lambda row: contract.read(path, key)):
        return
    row = contract.read(path, key) or {}
    changes = {"value": "second"} | {flag: False for flag in flags if flag != "is_shown_once"}
    if "comment" in flags:
        changes["comment"] = "changed text"
    # A variable that is shown once hides its value, so it is the last change.
    changes["is_shown_once"] = True
    if identifier:
        target = f"{path}/{row.get('id') or row.get('uuid')}"
        contract.patch(route + "/{env_id}", target, lambda: contract.read(path, key), changes, {"key": key})
    else:
        contract.patch(route, path, lambda: contract.read(path, key), changes,
                       {"key": key, "value": "second"}, keep=True)


def _bulk(contract, route, path, flags):
    key = "PROB_" + name()[-8:].upper()
    item = {"key": key, "value": "bulk"} | {f: True for f in flags if f != "is_shown_once"}
    response = contract.bench.http.request("PATCH", path + "/bulk", json={"data": [item]})
    if response.status_code >= 400:
        contract.add(f"PATCH {route}/bulk", "status", str(response.status_code))
        return
    row = contract.read(path, key)
    for field, value in item.items():
        got = _lookup(row, field)
        if got is not MISSING and not _same(field, got, value):
            contract.add(f"PATCH {route}/bulk", "changed", field)


def test_PROA_11(bench):
    """Keep every documented field of resource variables and shared variables."""
    contract = Contract(bench)
    place = _place(bench)
    app, _ = _application(bench, contract)
    database = bench.api("POST", "databases/redis", 201, place | {"name": name()})["uuid"]
    compose = f"services:\n  web:\n    image: {IMAGE}\n"
    service = bench.api("POST", "services", 201, place | {
        "name": name(), "docker_compose_raw": encoded(compose)})["uuid"]
    flags = ("is_literal", "is_multiline", "is_shown_once")
    for kind, path in (("applications", app), ("databases", "databases/" + database),
                       ("services", "services/" + service)):
        route = kind + "/{uuid}/envs"
        _variables(contract, route, path + "/envs", flags)
        _bulk(contract, route, path + "/envs", flags)
    project = "projects/" + place["project_uuid"]
    for route, path in (("team/envs", "team/envs"), ("projects/{uuid}/envs", project + "/envs"),
                        ("projects/{uuid}/environments/{name}/envs", project + "/environments/production/envs"),
                        ("servers/{uuid}/envs", f"servers/{place['server_uuid']}/envs")):
        _variables(contract, route, path, ("is_literal", "is_multiline", "is_shown_once", "comment"), True)
    contract.done()


def test_PROA_12(bench):
    """Keep every documented field of tasks, database backups, storages and volume backups."""
    contract = Contract(bench)
    place = _place(bench)
    app, _ = _application(bench, contract)
    path = app + "/scheduled-tasks"
    task = contract.create("applications/{uuid}/scheduled-tasks", path, {}, {
        "name": name(), "command": "echo one", "frequency": "0 1 1 1 *", "container": "web",
        "timeout": 111, "use_shell": False, "enabled": False}, lambda row: contract.read(path, row["uuid"]))
    if task:
        contract.patch("applications/{uuid}/scheduled-tasks/{task_uuid}", f"{path}/{task['uuid']}",
                       lambda: contract.read(path, task["uuid"]), {
                           "name": name(), "command": "echo two", "frequency": "0 2 1 1 *", "container": "worker",
                           "timeout": 222, "use_shell": True, "enabled": True})
    database = "databases/" + bench.api("POST", "databases/postgresql", 201, place | {"name": name()})["uuid"]
    path = database + "/backups"
    retention = {f"database_backup_retention_{part}_{where}": number for where in ("locally", "s3")
                 for part, number in (("amount", 3), ("days", 5), ("max_storage", 1.5))}
    backup = contract.create("databases/{uuid}/backups", path, {}, {
        "frequency": "0 1 1 1 *", "enabled": False, "dump_all": True, "timeout": 111,
        "missing_backup_notification_days": 9, **retention}, lambda row: contract.read(path, row["uuid"]))
    if backup:
        changes = {key: value + 1 for key, value in retention.items()}
        contract.patch("databases/{uuid}/backups/{scheduled_backup_uuid}", f"{path}/{backup['uuid']}",
                       lambda: contract.read(path, backup["uuid"]), {
                           "frequency": "0 2 1 1 *", "dump_all": False, "databases_to_backup": "postgres",
                           "timeout": 222, "missing_backup_notification_days": 11, **changes, "enabled": True})
    for kind, target in (("applications", app), ("databases", database)):
        route, path = kind + "/{uuid}/storages", target + "/storages"
        read = lambda uuid: contract.read(path, uuid)
        volume = contract.create(route, path, {"type": "persistent", "mount_path": "/proa"}, {"name": Send(MISSING, value="proa-" + name())},
                                 lambda row: read(row["uuid"]))
        if not volume:
            continue
        uuid = volume["uuid"]
        contract.patch(route, path, lambda: read(uuid), {
            "mount_path": "/proa-moved", "is_preview_suffix_enabled": False},
            {"uuid": uuid, "type": "persistent"})
        file = contract.create(route, path, {"type": "file", "mount_path": "/proa-file"}, {"content": "one"},
                               lambda row: read(row["uuid"]))
        if file:
            contract.patch(route, path, lambda: read(file["uuid"]), {"content": "two"},
                           {"uuid": file["uuid"], "type": "file"})
        schedule = {"frequency": "0 1 1 1 *"}
        made = bench.http.request("PUT", f"{path}/{uuid}/backups", json=schedule)
        if made.status_code >= 400:
            contract.add(f"PUT {route}/{{storage_uuid}}/backups", "status", str(made.status_code))
            continue
        contract.patch(route + "/{storage_uuid}/backups", f"{path}/{uuid}/backups",
                       lambda: contract.read(f"{path}/{uuid}/backups"), {
                           "enabled": False, "stop_during_backup": True, "retention_amount_locally": 3,
                           "retention_days_locally": 5, "retention_max_storage_locally": 1.5,
                           "retention_amount_s3": 4, "retention_days_s3": 6, "retention_max_storage_s3": 2.5,
                           "timeout": 111, "missing_backup_notification_days": 9},
                       schedule, method="PUT", keep=True)
    contract.done()


def test_PROA_13(bench):
    """Keep every documented field of a server and its cleanup and scanner settings."""
    contract = Contract(bench)
    host(bench)
    key = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": _private_key()})["uuid"]
    made = contract.create("servers", "servers", {
        "ip": f"192.0.2.{random.randint(10, 120)}", "private_key_uuid": key, "instant_validate": False},
        {"name": name(), "description": "created text", "port": 2222, "user": "proa", "proxy_type": "none"},
        lambda row: contract.read("servers/" + row["uuid"]))
    if made:
        path = "servers/" + made["uuid"]
        contract.patch("servers/{uuid}", path, lambda: contract.read(path), {
            "name": name(), "description": "changed text", "ip": f"192.0.2.{random.randint(130, 250)}",
            "port": 2223, "user": "proaother", "proxy_type": "caddy", "concurrent_builds": 3,
            "dynamic_timeout": 1234, "deployment_queue_limit": 17, "server_disk_usage_notification_threshold": 71,
            "server_disk_usage_check_frequency": "0 5 * * *", "server_disk_usage_notification_interval_hours": 7,
            "connection_timeout": 33, "wildcard_domain": "http://proa.example.com", "public_ipv4": "192.0.2.5",
            "public_ipv6": "2001:db8::5", "server_timezone": "Europe/Paris",
            "backup_compression_cpu_percentage": 25, "server_role": "build"},
            free=("proxy_type", "concurrent_builds"))
        contract.patch("servers/{uuid}/docker-cleanup", path + "/docker-cleanup",
                       lambda: contract.read(path + "/docker-cleanup"), {
                           "docker_cleanup_frequency": "0 3 * * *", "docker_cleanup_threshold": 61,
                           "force_docker_cleanup": False, "delete_unused_volumes": True,
                           "delete_unused_networks": True, "disable_application_image_retention": True})
        contract.patch("servers/{uuid}/image-scanning", path + "/image-scanning",
                       lambda: contract.read(path + "/image-scanning"), {
                           "image_scan_memory_mb": 1024, "image_scan_syft_timeout": 1200,
                           "image_scan_grype_timeout": 1800, "image_scan_cpus": 2, "image_rescan_days": 14})
    contract.done()


TEXTS = {
    "discord_webhook_url": "https://discord.com/api/webhooks/1/proa",
    "slack_webhook_url": "https://hooks.slack.com/services/T0/B0/proa", "telegram_token": "1:proa",
    "telegram_chat_id": "-1001", "pushover_user_key": "proauser", "pushover_api_token": "proatoken",
    "ntfy_server_url": "https://ntfy.sh", "ntfy_topic": "proa-topic", "gotify_server_url": "https://example.com",
    "gotify_token": "proatoken", "webhook_url": "https://example.com/proa", "smtp_from_address": "proa@example.com",
    "smtp_from_name": "Proa", "smtp_host": "192.31.196.10", "smtp_port": 2525, "smtp_encryption": "tls",
    "smtp_username": "proa", "smtp_password": "proa-password", "smtp_timeout": 22,
    "smtp_ehlo_domain": "proa.example.com",
}


def test_PROA_14(bench):
    """Keep every notification setting and team setting after other edits."""
    contract = Contract(bench)
    host(bench)
    for channel in ("email", "discord", "slack", "telegram", "pushover", "ntfy", "gotify", "webhook"):
        path = "notifications/" + channel
        current = contract.read(path)
        if not current:
            continue
        fields = {key: value for key, value in TEXTS.items() if key in current}
        fields |= {key: not value for key, value in current.items()
                   if type(value) is bool and key.endswith("_notifications")}
        contract.patch(path, path, lambda: contract.read(path), fields)
    current = contract.read("teams/current") or {}
    fields = {key: not current[key] for key in ("is_build_server_fallback_enabled", "scan_images_on_new_servers")
              if type(current.get(key)) is bool}
    contract.patch("team", "team", lambda: contract.read("teams/current"), fields)
    for key, value in fields.items():
        bench.http.request("PATCH", "team", json={key: not value})
    contract.done()


def _deployments(bench, app):
    return _rows(bench.api("GET", "deployments/applications/" + app), "deployments")


def _refuses_production(bench, app, query):
    """Send a deploy request that names no valid preview. It must not queue any deployment."""
    bench.step = "Check that the application has no deployment"
    check(not _deployments(bench, app), "The new application already has a deployment")
    bench.step = "Send the deploy request with a wrong pull request number"
    response = bench.http.request("POST", "deploy?" + query)
    check(response.status_code < 500, f"POST deploy returned {response.status_code}")
    bench.step = "Look for a production deployment"
    rows = _deployments(bench, app)
    for row in rows:
        bench.http.request("POST", f"deployments/{row.get('deployment_uuid')}/cancel")
    check(not rows, f"POST deploy returned {response.status_code} and started a production deployment")


def _disposable(bench):
    host(bench)
    contract = Contract(bench)
    path, _ = _application(bench, contract)
    return path.split("/")[1]


def test_PROA_15(bench):
    """Start no production deployment when the pull request number is a word."""
    app = _disposable(bench)
    _refuses_production(bench, app, f"uuid={app}&pr=twelve")


def test_PROA_16(bench):
    """Start no production deployment when the pull request number is negative."""
    app = _disposable(bench)
    _refuses_production(bench, app, f"uuid={app}&pull_request_id=-5")


def test_PROA_17(bench):
    """Start no production deployment by tag when the pull request number is a word."""
    app, tag = _disposable(bench), name()
    bench.step = "Tag the application"
    bench.api("POST", f"applications/{app}/tags", 201, {"tag_name": tag})
    _refuses_production(bench, app, f"tag={tag}&pr=twelve")


def test_PROA_18(bench):
    """Deploy no preview when text follows the pull request number."""
    app = _disposable(bench)
    bench.step = "Save a preview without a deployment"
    bench.api("POST", f"applications/{app}/previews", 201,
              {"pull_request_id": 7, "docker_tag": "1", "instant_deploy": False})
    _refuses_production(bench, app, f"uuid={app}&pr=7abc")


def test_PROA_19(bench):
    """Delete nothing when the request to keep a service on the server has an unknown value."""
    compose = f"services:\n  web:\n    image: {IMAGE}\n"
    service = bench.api("POST", "services", 201, _place(bench) | {
        "name": name(), "docker_compose_raw": encoded(compose)})["uuid"]
    bench.step = "Delete the service with an unknown value of delete_from_coolify_only"
    response = bench.http.request("DELETE", f"services/{service}?delete_from_coolify_only=y")
    check(400 <= response.status_code < 500,
          f"DELETE services returned {response.status_code} for an unknown keep value")
    bench.step = "Check that the service remains"
    bench.api("GET", "services/" + service)
