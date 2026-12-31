import hashlib
import json
import subprocess
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import urlsplit

import pytest

from ..bench import check, docker, name, wait
from ..deployment import containers, encoded, queue
from ..running import host, inspect

ADDRESS = "11.231.0.2"
PORT = 19615
BASE = f"http://{ADDRESS}:{PORT}"
TOKEN = "fixture-vault-token"
PYTHON = "python:3.12.11-alpine3.22"
COMPLEX = """  fixture 'double" $DOLLAR
second line  """
COMPOSE = f"""services:
  worker:
    image: {PYTHON}
    command: ["sleep", "86400"]
    init: true
    environment:
      PROBE_LINKED: ${{PROBE_LINKED}}
"""
BUILD = f"""FROM {PYTHON}
RUN --mount=type=secret,id=PROBE_LINKED --mount=type=secret,id=PROBE_EMPTY python -c "from pathlib import Path; from hashlib import sha256; p=Path('/run/secrets'); Path('/probe-build').write_text(' '.join(sha256((p/k).read_bytes()).hexdigest() if (p/k).exists() else 'missing' for k in ('PROBE_LINKED','PROBE_EMPTY')))"
CMD ["sleep", "86400"]
"""


@pytest.fixture(scope="module")
def provider(instance, tmp_path_factory):
    """Serve the Vault fixture and a read-only Git fixture on a runner-local address."""
    bench = instance
    bench.step = "Bind the fake provider address locally on the runner"
    subprocess.run(["sudo", "-n", "ip", "addr", "add", ADDRESS + "/32", "dev", "lo"],
                   check=True, capture_output=True, timeout=30)
    records = {}
    root = tmp_path_factory.mktemp("secret-provider")

    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(root), **kwargs)

        def log_message(self, *args):
            pass

        def reply(self, status, data):
            body = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlsplit(self.path).path
            if path.startswith("/repo/.git/"):
                return super().do_GET()
            if self.headers.get("X-Vault-Token") != TOKEN:
                return self.reply(403, {"errors": ["Fixture token rejected"]})
            if path == "/v1/auth/token/lookup-self":
                return self.reply(200, {"data": {"id": "fixture"}})
            key = path.removeprefix("/v1/secret/data/")
            if key not in records:
                return self.reply(404, {"errors": ["Fixture path is missing"]})
            data = records[key]
            if data is None:
                return self.reply(503, {"errors": ["Fixture provider unavailable"]})
            return self.reply(200, {"data": {"data": data}})

    server = ThreadingHTTPServer((ADDRESS, PORT), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host(bench)
        bench.step = "Register the local Vault fixture as an integration token"
        token = bench.api("POST", "security/integration-tokens", 201, {
            "provider": "vault", "name": name(), "token": TOKEN, "metadata": {"base_url": BASE},
        })["uuid"]
        yield token, records, root
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        # Keep the address on loopback until the runner exits. A late worker retry
        # must fail locally even after the fake listener has shut down.


def _app(bench, kind="dockerimage", **fields):
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    payload = {"name": name(), "project_uuid": project, "environment_uuid": environment,
               "server_uuid": server, "autogenerate_domain": False, "health_check_enabled": False}
    if kind == "dockerimage":
        payload.update(docker_registry_image_name="redis", docker_registry_image_tag="7.4.7-alpine",
                       ports_exposes="6379")
    bench.step = "Create the stopped fixture application"
    return "applications/" + bench.api("POST", "applications/" + kind, 201, payload | fields)["uuid"]


def _link(bench, provider, resource, values, *, source="default"):
    token, records, _ = provider
    path = name()
    records[path] = values
    bench.step = "Link the resource to the local secret source"
    bench.api("PATCH", resource + "/secret-manager", 200, {
        "name": source, "integration_token_uuid": token, "settings": {"mount": "secret", "path": path},
    })
    return path


def _env(bench, route, key, source="default", remote=None, *, build=False, preview=False):
    branch = remote or key
    if source != "default":
        branch = source + "." + branch
    bench.step = "Save the symbolic environment reference"
    bench.api("POST", route + "/envs", 201, {
        "key": key, "value": "{{vault." + branch + "}}", "is_buildtime": build,
        "is_runtime": True, "is_preview": preview,
    })


def _deployment(bench, uuid, expected="finished"):
    bench.step = "Wait for the deployment outcome"

    def complete():
        row = bench.api("GET", "deployments/" + uuid)
        if row["status"] in ("queued", "in_progress"):
            return None
        check(row["status"] == expected, "The deployment reported an unexpected result")
        return row

    return wait(complete, "a terminal deployment result", 150)


def _container(bench, route, *, preview="0"):
    bench.step = "Find the running container of the requested release"

    def located():
        rows = [row for cid in containers(route.split("/")[1]) if (row := inspect(cid))
                and row["State"]["Running"] and str(row["Config"]["Labels"].get("coolify.pullRequestId", "0")) == preview]
        return rows[0] if len(rows) == 1 else None

    return wait(located, "one running container for the release", 45)


def _deploy(bench, route, expected="finished"):
    return _deployment(bench, queue(bench, route.split("/")[1]), expected)


def _runtime(row, key, expected):
    values = dict(item.split("=", 1) for item in row["Config"]["Env"])
    check(values.get(key) == expected, "The runtime value differs from the provider entry")


def _build(bench, row, first, second):
    bench.step = "Compare build digests without reading synthetic values from build logs"
    digests = " ".join(hashlib.sha256(value.encode()).hexdigest() for value in (first, second))
    check(docker("exec", row["Id"], "cat", "/probe-build") == digests,
          "The build received a changed or missing value")


def test_PRSM_01(bench, provider):
    """Preserve an empty secret and a multiline secret in both the build and the container."""
    route = _app(bench, "dockerfile", dockerfile=encoded(BUILD), use_build_secrets=True, ports_exposes="8080")
    _link(bench, provider, route, {"PROBE_LINKED": COMPLEX, "PROBE_EMPTY": ""})
    for key in ("PROBE_LINKED", "PROBE_EMPTY"):
        _env(bench, route, key, build=True)
    _deploy(bench, route)
    row = _container(bench, route)
    _runtime(row, "PROBE_LINKED", COMPLEX)
    _runtime(row, "PROBE_EMPTY", "")
    _build(bench, row, COMPLEX, "")


def test_PRSM_02(bench, provider):
    """Rebuild an unchanged Dockerfile when the provider rotates a linked build value."""
    route = _app(bench, "dockerfile", dockerfile=encoded(BUILD), use_build_secrets=True, ports_exposes="8080")
    first, second = name(), name()
    path = _link(bench, provider, route, {"PROBE_LINKED": first, "PROBE_EMPTY": "control"})
    for key in ("PROBE_LINKED", "PROBE_EMPTY"):
        _env(bench, route, key, build=True)
    _deploy(bench, route)
    old = _container(bench, route)
    _build(bench, old, first, "control")

    bench.step = "Rotate the value in the fake provider and redeploy without forcing the build"
    provider[1][path] = {"PROBE_LINKED": second, "PROBE_EMPTY": "control"}
    _deploy(bench, route)
    row = _container(bench, route)
    _runtime(row, "PROBE_LINKED", second)
    _build(bench, row, second, "control")


def test_PRSM_03(bench, provider):
    """Keep the old application release after either a missing key or a provider failure."""
    route = _app(bench)
    marker = name()
    path = _link(bench, provider, route, {"PROBE_LINKED": marker})
    _env(bench, route, "PROBE_LINKED")
    _deploy(bench, route)
    old = _container(bench, route)
    _runtime(old, "PROBE_LINKED", marker)
    for response, diagnostics in (({}, ("missing secret",)),
                                  (None, ("could not fetch secrets", "failed to fetch secrets"))):
        bench.step = "Make the linked entry unavailable and redeploy"
        provider[1][path] = response
        failed = _deploy(bench, route, "failed")
        bench.step = "Check the deployment diagnostic and the original running container"
        logs = json.dumps(failed.get("logs", "")).lower()
        check(any(diagnostic in logs for diagnostic in diagnostics),
              "The failed deployment lacks the expected secret-source diagnostic")
        row = inspect(old["Id"])
        check(row and row["State"]["Running"] and row["State"]["StartedAt"] == old["State"]["StartedAt"],
              "A failed secret fetch replaced or restarted the old release")
        _runtime(row, "PROBE_LINKED", marker)


def test_PRSM_04(bench, provider):
    """Use the preview's named source for a key that also exists in the production source."""
    route = _app(bench, is_preview_deployments_enabled=True)
    production, preview = name(), COMPLEX
    _link(bench, provider, route, {"PROBE_LINKED": production})
    _link(bench, provider, route, {"PROBE_LINKED": preview}, source="review")
    # Production creation can fill a preview variable when one does not already exist.
    _env(bench, route, "PROBE_LINKED", "review", preview=True)
    _env(bench, route, "PROBE_LINKED")
    bench.step = "Deploy only the image preview"
    result = bench.api("POST", route + "/previews", 201, {"pull_request_id": 42, "docker_tag": "7.4.7-alpine"})
    _deployment(bench, result["deployment_uuid"])
    _runtime(_container(bench, route, preview="42"), "PROBE_LINKED", preview)


def _git_fixture(root):
    repo = Path(root) / "repo"
    repo.mkdir()
    (repo / "docker-compose.yml").write_text(COMPOSE)
    # This commit belongs only to the throwaway Git repository served by the fixture.
    for args in (("init", "-qb", "main"), ("add", "docker-compose.yml"),
                 ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                  "commit", "-qm", "Compose fixture"), ("update-server-info",)):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=30)


def test_PRSM_05(bench, provider):
    """Resolve quoted multiline values in the environment of a Git-backed Compose application."""
    bench.step = "Publish a disposable Compose repository on the local fixture server"
    _git_fixture(provider[2])
    route = _app(bench, "public", git_repository=BASE + "/repo/.git", git_branch="main",
                 build_pack="dockercompose")
    _link(bench, provider, route, {"PROBE_LINKED": COMPLEX}, source="compose")
    _env(bench, route, "PROBE_LINKED", "compose")
    _deploy(bench, route)
    _runtime(_container(bench, route), "PROBE_LINKED", COMPLEX)


def test_PRSM_06(bench, provider):
    """Pass an empty linked value through Compose service interpolation without using its fallback."""
    project = bench.project()
    compose = COMPOSE.replace("${PROBE_LINKED}", "${PROBE_LINKED-fallback}")
    bench.step = "Create the stopped Compose service"
    uid = bench.api("POST", "services", 201, {"project_uuid": project, "environment_name": "production",
                                              "server_uuid": bench.server, "name": name(),
                                              "docker_compose_raw": encoded(compose)})["uuid"]
    route = "services/" + uid
    _link(bench, provider, route, {"PROBE_LINKED": ""})
    bench.step = "Replace the generated Compose variable with a linked reference"
    rows = bench.api("GET", route + "/envs")
    method = "PATCH" if any(row["key"] == "PROBE_LINKED" for row in rows) else "POST"
    bench.api(method, route + "/envs", 201, {"key": "PROBE_LINKED", "value": "{{vault.PROBE_LINKED}}"})
    bench.step = "Start the service and read the expanded runtime value"
    bench.api("POST", route + "/start", 200, {})

    def running_part():
        row = inspect("worker-" + uid)
        return row if row and row["State"]["Running"] else None

    _runtime(wait(running_part, "the Compose worker", 90), "PROBE_LINKED", "")


def test_PRSM_07(bench, provider):
    """Keep both named sources and their settings when a cloned application moves projects."""
    original = _app(bench)
    settings = {tag: _link(bench, provider, original, {"PROBE_LINKED": name()}, source=tag)
                for tag in ("first", "second")}
    _env(bench, original, "PROBE_LINKED", source="second")
    bench.step = "Clone the stopped application to the existing Docker destination"
    destinations = bench.api("GET", f"servers/{bench.server}/destinations")
    clone = bench.api("POST", original + "/clone", 201, {"destination_uuid": destinations[0]["uuid"]})
    route = "applications/" + clone["uuid"]
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Move the clone to another project on the same team"
    bench.api("POST", route + "/move", 200, {"environment_uuid": env})

    bench.step = "Verify each copied source before deploying the moved clone"
    for tag, path in settings.items():
        linked = bench.api("GET", route + "/secret-manager?name=" + tag)
        check(linked.get("integration_token_uuid") == provider[0] and linked.get("settings", {}).get("path") == path,
              "A named source or its settings were lost during clone or move")
    _deploy(bench, route)
    _runtime(_container(bench, route), "PROBE_LINKED", provider[1][settings["second"]]["PROBE_LINKED"])


def test_PRSM_08(bench, provider):
    """Import a long secret catalog without losing its tail or replacing an existing reference."""
    route = _app(bench)
    entries = {f"PROBE_{index:03d}": "fixture" for index in range(151)}
    entries["not-an-env-key"] = "fixture"
    _link(bench, provider, route, entries, source="catalog")
    _env(bench, route, "PROBE_150", "catalog", remote="PROBE_000")
    _env(bench, route, "PROBE_149", "catalog", remote="PROBE_001", preview=True)
    bench.step = "List the complete catalog and import all valid keys"
    api = route + "/secret-manager"
    keys = bench.api("GET", api + "/keys?name=catalog")["keys"]
    check(len(keys) == len(entries) and set(keys) == entries.keys(), "The provider catalog was truncated or duplicated")
    first = bench.api("POST", api + "/import?name=catalog", 200, {})
    expected = entries.keys() - {"PROBE_150", "not-an-env-key"}
    check(set(first["imported"]) == expected, "The import lost keys or replaced an existing reference")
    check(first["skipped"] == ["not-an-env-key"], "The importer did not report the invalid key")
    bench.step = "Repeat the import and verify the existing reference at the tail"
    second = bench.api("POST", api + "/import?name=catalog", 200, {})
    check(not second["imported"], "The repeated import created duplicate references")
    rows = bench.api("GET", route + "/envs")
    check(any(row["key"] == "PROBE_150" and row.get("value") == "{{vault.catalog.PROBE_000}}"
              for row in rows if not row.get("is_preview")), "The tail reference was overwritten or is missing")
    check(any(row["key"] == "PROBE_149" and row.get("value") == "{{vault.catalog.PROBE_001}}"
              for row in rows if row.get("is_preview")), "The import overwrote the preview reference")
