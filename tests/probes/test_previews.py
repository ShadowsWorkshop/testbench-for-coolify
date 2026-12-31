"""Exercise signed application webhooks and preview deployments using local Git refs."""
from contextlib import contextmanager, suppress
import errno
import hmac
import ipaddress
import json
import os
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

import httpx
import pytest

from ..bench import BASE, CheckFailed, check, docker as run_docker, name, wait
from ..deployment import queue
from ..running import host, inspect

IMAGE = "python:3.12.11-alpine3.22"
DOCKERFILE = """FROM nginx:1.29.4-alpine
COPY site/ /usr/share/nginx/html/
EXPOSE 80
"""
MAIN = "refs/heads/main"
SHARD_BUDGET = 300


def _time_left(bench):
    left = bench.preview_deadline - time.monotonic()
    check(left > 0, "The preview shard ran out of time")
    return left


def _wait(bench, probe, expected, timeout=25):
    def bounded():
        _time_left(bench)
        return probe()

    return wait(bounded, expected, min(timeout, max(1, int(_time_left(bench)))))


def _docker(*args):
    try:
        return run_docker(*args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        raise CheckFailed("The preview fixture Docker command failed") from None


def _go_sqlite(bench):
    return not bench.php and os.environ.get("DATABASE") == "sqlite"


def _git(*args, env=None, missing_ok=False):
    try:
        result = subprocess.run(["git", *args], env=env, capture_output=True, timeout=6)
    except (OSError, subprocess.TimeoutExpired):
        if missing_ok:
            return None
        raise CheckFailed("The local Git fixture command did not finish") from None
    if result.returncode and missing_ok:
        return None
    check(result.returncode == 0, "The local Git fixture command failed")
    return result.stdout.decode().strip()


class Repository:
    def __init__(self, directory):
        self.slug = name()
        self.full_name = f"fixtures/{self.slug}"
        self.git_dir = directory / (self.full_name + ".git")
        self.work_tree = directory / "work"
        self.work_tree.mkdir()
        self.env = os.environ | dict(GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.test",
                                     GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.test",
                                     GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        _git("init", "--bare", "--initial-branch=main", str(self.git_dir))
        self.base = self.commit(MAIN, {"Dockerfile": DOCKERFILE, "site/index.html": "production",
                                      "site/obsolete.txt": "old", "docs/note.txt": "first"})
        self.url = None

    def publish(self, served):
        """Move the bare repository into the served folder."""
        target = served / (self.full_name + ".git")
        target.parent.mkdir(parents=True)
        self.git_dir = self.git_dir.rename(target)

    def git(self, *args):
        return _git(f"--git-dir={self.git_dir}", f"--work-tree={self.work_tree}", *args, env=self.env)

    def commit(self, ref, files, parent=None, message="Update fixture"):
        for path, contents in files.items():
            path = self.work_tree / path
            if contents is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(contents, encoding="utf-8")
        self.git("add", "--all")
        tree = self.git("write-tree")
        parents = ["-p", parent] if parent else []
        sha = self.git("commit-tree", tree, *parents, "-m", message)
        self.git("update-ref", ref, sha)
        # The static HTTP server reads the ref list from this file.
        self.git("update-server-info")
        return sha

    def pull(self, marker, number=1, parent=None):
        ref = f"refs/pull/{number}/head"
        sha = self.commit(ref, {"site/index.html": marker}, parent or self.base)
        self.git("update-ref", f"refs/heads/preview-{number}", sha)
        self.git("update-server-info")
        return sha


@contextmanager
def _repository(bench, *, keep_sqlite=False):
    if _go_sqlite(bench) and not keep_sqlite:
        pytest.skip("Go with SQLite returns HTTP 500 for manual webhooks. PRPV-01 tracks this finding.")
    if not hasattr(bench, "preview_deadline"):
        bench.preview_deadline = time.monotonic() + SHARD_BUDGET
    _time_left(bench)
    host(bench)
    bench.step = "Start the runner Git HTTP fixture"
    with TemporaryDirectory() as temporary:
        directory, served = Path(temporary), Path(temporary) / "served"
        served.mkdir()
        repo = Repository(directory)
        # Only the bare repository is served, not the work tree.
        repo.publish(served)
        gateway = _docker("network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
        check(gateway, "The Docker host gateway is missing")
        try:
            _docker("run", "-d", "--rm", "--name", repo.slug, "-p", f"{gateway}::8080",
                   "-v", f"{served}:/repos:ro", IMAGE,
                   "python", "-m", "http.server", "8080", "--directory", "/repos")
            endpoint = _docker("port", repo.slug, "8080/tcp")
            port = endpoint.partition("\n")[0].rpartition(":")[2]
            check(port.isdecimal(), "Docker did not publish the Git HTTP fixture port")
            repo.url = f"http://{gateway}:{port}/{repo.full_name}.git"
            bench.step = "Verify that Git serves the main ref from the runner"
            _wait(bench, lambda: bool(_git("ls-remote", repo.url, MAIN, env=repo.env, missing_ok=True)),
                  "the local Git ref", 15)
            yield repo
        finally:
            with suppress(CheckFailed):
                _docker("rm", "-f", repo.slug)


def _application(bench, repo, provider="github", **settings):
    _time_left(bench)
    project = bench.project()
    bench.step = "Create a Git application for the local repository"
    app = bench.api("POST", "applications/public", 201, dict(
        name=name(), project_uuid=project, environment_name="production", server_uuid=bench.server,
        git_repository=repo.url, git_branch="main", build_pack="dockerfile", ports_exposes="80",
        autogenerate_domain=False, instant_deploy=False, is_auto_deploy_enabled=True,
        is_preview_deployments_enabled=True,
        # The dumb HTTP fixture cannot serve a shallow clone.
        is_git_shallow_clone_enabled=False))["uuid"]
    route = f"applications/{app}"
    secret = secrets.token_hex(24)
    bench.step = "Save the manual webhook secret and application settings"
    bench.api("PATCH", route, 200, {f"manual_webhook_secret_{provider}": secret,
                                   "health_check_enabled": False, "is_force_https_enabled": False} | settings)
    return route, secret


def _event(bench, provider, event, secret, payload):
    timeout = min(10, _time_left(bench))
    body = json.dumps(payload, separators=(",", ":")).encode()
    delivery = str(uuid4())
    headers = {"Content-Type": "application/json"}
    if provider == "github":
        signature = hmac.digest(secret.encode(), body, "sha256").hex()
        headers |= {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery,
                    "X-Hub-Signature-256": f"sha256={signature}"}
    else:
        headers |= {"X-Gitlab-Event": "Push Hook", "X-Gitlab-Event-UUID": delivery, "X-Gitlab-Token": secret}
    try:
        response = httpx.post(f"{BASE}/webhooks/source/{provider}/events/manual", content=body,
                              headers=headers, trust_env=False, timeout=timeout)
    except httpx.TransportError:
        raise CheckFailed("The manual webhook did not return an HTTP response") from None
    check(response.status_code == 200, f"The manual webhook returned HTTP {response.status_code}")


def _pr(bench, repo, secret, action, sha, number=1, before=None, title="Update fixture"):
    repository = {"id": 517, "full_name": repo.full_name, "fork": False}
    payload = dict(action=action, number=number, repository=repository, pull_request=dict(
        number=number, html_url=f"http://fixture.example.test/{repo.full_name}/pull/{number}",
        title=title, merged=False, head=dict(ref=f"preview-{number}", sha=sha, repo=repository),
        base=dict(ref="main", sha=repo.base, repo=repository)))
    if before:
        payload |= dict(before=before, after=sha)
    bench.step = f"Deliver the signed pull request {action} event"
    _event(bench, "github", "pull_request", secret, payload)


def _push(bench, repo, secret, before, after, commits, branch="main", provider="github", total=None):
    payload = dict(ref=f"refs/heads/{branch}", before=before, after=after, commits=commits)
    if provider == "gitlab":
        payload |= dict(object_kind="push", event_name="push", checkout_sha=after,
                        project={"id": 517, "path_with_namespace": repo.full_name},
                        total_commits_count=total if total is not None else len(commits))
    else:
        payload |= dict(repository=dict(id=517, full_name=repo.full_name), size=len(commits),
                        distinct_size=len(commits), deleted=False, head_commit=commits[-1])
    bench.step = f"Deliver the signed {provider} push event"
    _event(bench, provider, "push", secret, payload)


def _commit(sha, message, **paths):
    return dict(id=sha, message=message, added=[], removed=[], modified=[]) | paths


def _history(bench, route):
    app = route.split("/")[1]
    reply = bench.api("GET", f"deployments/applications/{app}")
    return (reply.get("deployments") if isinstance(reply, dict) else reply) or []


def _finished(bench, deployment):
    bench.step = "Wait for the deployment to finish"

    def complete():
        row = bench.api("GET", f"deployments/{deployment}")
        status = row["status"]
        if status in ("queued", "in_progress", "pending"):
            return False
        check(status != "skipped", "Coolify skipped the expected deployment")
        check(status == "finished", "Coolify did not finish the expected deployment")
        return True

    _wait(bench, complete, "the deployment to finish", 35)


def _deployed(bench, route, sha, number=0):
    bench.step = "Find the deployment for the delivered commit and target"

    def queued():
        return next((row["deployment_uuid"] for row in _history(bench, route)
                     if row.get("commit") == sha and int(row.get("pull_request_id") or 0) == number), None)

    deployment = _wait(bench, queued, "a deployment record for the delivered commit")
    _finished(bench, deployment)


def _rows(bench, route):
    reply = bench.api("GET", route + "/previews")
    return ((reply.get("previews") or reply.get("data")) if isinstance(reply, dict) else reply) or []


def _containers(route, number, all_states=False):
    app = route.split("/")[1]
    args = ["ps", "-aq" if all_states else "-q", "--filter", f"name=^/{app}-"]
    try:
        return [row for item in _docker(*args).splitlines() if (row := inspect(item))
                and int((row["Config"]["Labels"] or {}).get("coolify.pullRequestId") or 0) == number]
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        raise CheckFailed("The runner could not inspect the preview containers") from None


def _container_http(row, path="/"):
    if not row["State"]["Running"]:
        return None, "The deployment target container is not running"
    networks = row["NetworkSettings"].get("Networks") or {}
    network = next(iter(networks.values()), {})
    try:
        address = ipaddress.ip_address(network.get("IPAddress") or network.get("GlobalIPv6Address") or "")
    except ValueError:
        return None, "The deployment target container has no address on its first network"
    exposed = row["Config"].get("ExposedPorts") or {}
    port = next((entry.removesuffix("/tcp") for entry in exposed if entry.endswith("/tcp")), None)
    if not port:
        return None, "The deployment target container has no exposed TCP port"
    hostname = f"[{address}]" if address.version == 6 else str(address)
    try:
        return httpx.get(f"http://{hostname}:{port}{path}", timeout=2, trust_env=False), None
    except httpx.TransportError as error:
        cause = error
        while cause is not None:
            if isinstance(cause, OSError) and cause.errno == errno.ECONNREFUSED:
                return None, "The deployment target refused the HTTP connection"
            cause = cause.__cause__
        return None, "The deployment target did not respond to the HTTP connection"


def _container(bench, route, number, marker):
    bench.step = "Wait for the selected container to serve the expected Git marker"
    reason = "No running container appeared for the deployment target"

    def ready():
        nonlocal reason
        rows = _containers(route, number, all_states=True)
        if not rows:
            reason = "No container appeared for the deployment target"
        for row in sorted(rows, key=lambda row: (row["State"]["Running"], row["State"]["StartedAt"]), reverse=True):
            reply, failure = _container_http(row)
            if failure:
                reason = failure
            elif reply.status_code != 200:
                reason = "The deployment target returned an unexpected HTTP status code"
            elif reply.text != marker:
                reason = "The deployment target served unexpected HTTP content"
            else:
                return row
            if row["State"]["Running"]:
                break
        return None

    try:
        return _wait(bench, ready, "the deployed Git marker over HTTP", 20)
    except CheckFailed as error:
        if not str(error).startswith("Expected the deployed Git marker over HTTP"):
            raise
        raise CheckFailed(reason) from None


def _http(bench, hostname, marker=None):
    bench.step = ("Wait for the proxy to withdraw the closed preview domain" if marker is None
                  else "Check that the preview responds through the proxy")

    def answer():
        try:
            reply = httpx.get("http://127.0.0.1/", headers={"Host": hostname}, timeout=3, trust_env=False)
        except httpx.TransportError:
            return False
        return reply.status_code in (404, 503) if marker is None else reply.status_code == 200 and reply.text == marker

    _wait(bench, answer, "the expected preview response through the proxy", 20)


def _start_proxy(bench):
    bench.step = "Start the Coolify proxy through the API"
    route = f"servers/{bench.server}/proxy"

    def ready():
        return (row := inspect("coolify-proxy")) and row["State"]["Running"]

    try:
        if ready():
            return
        if (bench.api("GET", route).get("proxy_type") or "").upper() in ("", "NONE"):
            bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
        else:
            bench.api("POST", route + "/restart", 200, {})
        _wait(bench, ready, "the proxy container to run")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        raise CheckFailed("The preview fixture proxy could not start") from None


def _closed(bench, route, number):
    bench.step = "Wait for the closed preview record to disappear"
    _wait(bench, lambda: all(int(row["pull_request_id"]) != number for row in _rows(bench, route)),
          "removal of the preview record", 20)
    bench.step = "Wait for removal of the closed preview containers"
    _wait(bench, lambda: not _containers(route, number, all_states=True), "removal of the preview containers", 20)


def _preview(bench, route, number):
    rows = [row for row in _rows(bench, route) if int(row["pull_request_id"]) == number]
    check(len(rows) == 1, "The pull request does not have exactly one preview record")
    return rows[0]


def test_PRPV_01(bench):
    """Open, update and close a GitHub preview through signed manual webhooks."""
    with _repository(bench, keep_sqlite=True) as repo:
        if not _go_sqlite(bench):
            _start_proxy(bench)
        hostname = repo.slug + ".preview.test"
        route, secret = _application(bench, repo, domains=f"http://{hostname}",
                                     preview_url_template="review-{{pr_id}}.{{domain}}")
        bench.step = "Publish the first Git pull request ref"
        first = repo.pull("first preview")
        _pr(bench, repo, secret, "opened", first)
        if _go_sqlite(bench):
            _start_proxy(bench)
        _deployed(bench, route, first, 1)
        _container(bench, route, 1, "first preview")
        preview = _preview(bench, route, 1)
        preview_host = "review-1." + hostname
        _http(bench, preview_host, "first preview")
        bench.step = "Move the pull request ref to a second commit"
        second = repo.pull("second preview", parent=first)
        _pr(bench, repo, secret, "synchronize", second, before=first)
        _deployed(bench, route, second, 1)
        _container(bench, route, 1, "second preview")
        bench.step = "Check that synchronize reused the preview record"
        check(_preview(bench, route, 1)["uuid"] == preview["uuid"], "Synchronize created another preview record")
        _http(bench, preview_host, "second preview")
        _pr(bench, repo, secret, "closed", second)
        _closed(bench, route, 1)
        _http(bench, preview_host)


def test_PRPV_02(bench):
    """Use the preview template placeholders as shown in the configuration UI."""
    with _repository(bench) as repo:
        hostname = repo.slug + ".preview.test"
        route, secret = _application(bench, repo, domains=f"http://{hostname}",
                                     preview_url_template="review-{{ pr_id }}.{{ domain }}")
        bench.step = "Publish the pull request ref"
        sha = repo.pull("templated preview")
        _pr(bench, repo, secret, "opened", sha)
        bench.step = "Wait for the preview record with its rendered domain"
        rows = _wait(bench, lambda: _rows(bench, route), "the preview record")
        check(len(rows) == 1 and rows[0].get("domains", rows[0].get("fqdn")) == f"http://review-1.{hostname}",
              "The preview domain did not expand the documented placeholders")
        _deployed(bench, route, sha, 1)
        _container(bench, route, 1, "templated preview")


def _production(bench, route):
    deployment = queue(bench, route.split("/")[1])
    _finished(bench, deployment)
    return _container(bench, route, 0, "production")


def test_PRPV_03(bench):
    """Apply a changed preview environment value without changing the production container."""
    with _repository(bench) as repo:
        route, secret = _application(bench, repo)
        env = dict(key="PROBE_MODE", is_runtime=True, is_buildtime=False)
        bench.step = "Save different production and preview values"
        bench.api("POST", route + "/envs", 201, env | {"value": "production"})
        bench.api("PATCH", route + "/envs/bulk", 201,
                  {"data": [env | {"is_preview": True, "value": "preview-original"}]})
        production = _production(bench, route)
        bench.step = "Publish a preview of the same application"
        first = repo.pull("first preview")
        _pr(bench, repo, secret, "opened", first)
        _deployed(bench, route, first, 1)
        preview = _container(bench, route, 1, "first preview")
        bench.step = "Read the initial values from the two live containers"
        check(_docker("exec", production["Id"], "printenv", "PROBE_MODE") == "production",
              "Production did not receive its own value")
        check(_docker("exec", preview["Id"], "printenv", "PROBE_MODE") == "preview-original",
              "The preview did not receive its own value")
        bench.step = "Change only the preview environment and publish another commit"
        bench.api("PATCH", route + "/envs", 201, env | {"is_preview": True, "value": "preview-updated"})
        second = repo.pull("second preview", parent=first)
        _pr(bench, repo, secret, "synchronize", second, before=first)
        _deployed(bench, route, second, 1)
        preview = _container(bench, route, 1, "second preview")
        bench.step = "Read the updated preview value and confirm production kept its value"
        check(_docker("exec", preview["Id"], "printenv", "PROBE_MODE") == "preview-updated",
              "The new preview kept its old environment value")
        check(_docker("exec", production["Id"], "printenv", "PROBE_MODE") == "production",
              "The preview environment change affected production")


def _volume(row):
    mounts = [mount for mount in row["Mounts"] if mount["Destination"] == "/probe-data"]
    check(len(mounts) == 1 and mounts[0]["Type"] == "volume", "The container has no named probe volume")
    return mounts[0]["Name"]


def _volume_exists(volume):
    try:
        return bool(run_docker("volume", "inspect", volume))
    except subprocess.CalledProcessError:
        return False
    except (subprocess.TimeoutExpired, OSError):
        raise CheckFailed("The runner could not inspect the preview volume") from None


def test_PRPV_04(bench):
    """Isolate a suffixed preview volume and clean it up without deleting production data."""
    with _repository(bench) as repo:
        route, secret = _application(bench, repo)
        bench.step = "Create a named application volume with the preview suffix enabled"
        volume = bench.api("POST", route + "/storages", 201,
                           dict(type="persistent", name="probe-data", mount_path="/probe-data"))["uuid"]
        bench.api("PATCH", route + "/storages", 200,
                  dict(type="persistent", uuid=volume, is_preview_suffix_enabled=True))
        production = _production(bench, route)
        bench.step = "Write a marker into the production volume and publish a pull request"
        _docker("exec", production["Id"], "sh", "-ec", "printf production > /probe-data/marker")
        sha = repo.pull("preview with a volume")
        _pr(bench, repo, secret, "opened", sha)
        _deployed(bench, route, sha, 1)
        preview = _container(bench, route, 1, "preview with a volume")
        bench.step = "Compare Docker's volume names and the data in the mounted preview directory"
        base_volume, preview_volume = _volume(production), _volume(preview)
        check(preview_volume == base_volume + "-pr-1", "Docker mounted the wrong named preview volume")
        _docker("exec", preview["Id"], "sh", "-ec", "printf preview > /probe-data/marker")
        check(_docker("exec", production["Id"], "cat", "/probe-data/marker") == "production",
              "Writing to the preview volume changed production data")
        _pr(bench, repo, secret, "closed", sha)
        _closed(bench, route, 1)
        bench.step = "Verify cleanup removed the preview volume and kept the production marker"
        _wait(bench, lambda: not _volume_exists(preview_volume), "removal of the named preview volume", 20)
        check(_docker("exec", production["Id"], "cat", "/probe-data/marker") == "production",
              "Closing the preview changed the production volume")


def test_PRPV_05(bench):
    """Close an existing preview after disabling new preview deployments."""
    with _repository(bench) as repo:
        route, secret = _application(bench, repo)
        bench.step = "Publish a pull request before previews are disabled"
        sha = repo.pull("existing preview")
        _pr(bench, repo, secret, "opened", sha)
        _deployed(bench, route, sha, 1)
        _container(bench, route, 1, "existing preview")
        bench.step = "Disable preview deployments without manually deleting the existing preview"
        bench.api("PATCH", route, 200, {"is_preview_deployments_enabled": False})
        _pr(bench, repo, secret, "closed", sha)
        _closed(bench, route, 1)


def _no_deploy(bench, route, *accepted):
    bench.step = "Check that the ignored commit did not queue a deployment"
    check(not any(row.get("commit") not in accepted and row.get("status") != "skipped"
                  for row in _history(bench, route)), "An ignored event queued a deployment")


def test_PRPV_06(bench):
    """Ignore an unwatched push and deploy when a later push removes a watched file."""
    with _repository(bench) as repo:
        route, secret = _application(bench, repo, watch_paths="site/**")
        bench.step = "Commit a change outside the watched path"
        docs = repo.commit(MAIN, {"docs/note.txt": "second"}, parent=repo.base)
        _push(bench, repo, secret, repo.base, docs, [_commit(docs, "Update docs", modified=["docs/note.txt"])])
        _no_deploy(bench, route)
        bench.step = "Commit deletion of a watched file"
        removed = repo.commit(MAIN, {"site/obsolete.txt": None}, parent=docs)
        _push(bench, repo, secret, docs, removed, [_commit(removed, "Remove old file", removed=["site/obsolete.txt"])])
        _deployed(bench, route, removed)
        container = _container(bench, route, 0, "production")
        bench.step = "Check that the deployed tree no longer contains the deleted file"
        reply, failure = _container_http(container, "/obsolete.txt")
        check(reply is not None, failure)
        check(reply.status_code == 404, "The deleted file request returned an unexpected HTTP status code")
        _no_deploy(bench, route, removed)


def test_PRPV_07(bench):
    """Deploy a GitLab push when its truncated commit list omits the watched change."""
    with _repository(bench) as repo:
        route, secret = _application(bench, repo, provider="gitlab", watch_paths="site/**")
        bench.step = "Create a 21-commit push with the watched change in its oldest commit"
        sha = repo.commit(MAIN, {"site/index.html": "watched change"}, parent=repo.base)
        visible = []
        for revision in range(20):
            _time_left(bench)
            sha = repo.commit(MAIN, {"docs/note.txt": f"revision {revision}"}, parent=sha, message="Update docs")
            visible.append(_commit(sha, "Update docs", modified=["docs/note.txt"]))
        _push(bench, repo, secret, repo.base, sha, visible, provider="gitlab", total=21)
        _deployed(bench, route, sha)
        _container(bench, route, 0, "watched change")


def test_PRPV_08(bench):
    """Skip a push with only skip markers and deploy a mixed push with a normal commit."""
    with _repository(bench) as repo:
        route, secret = _application(bench, repo)
        bench.step = "Create a push with a case-insensitive skip marker"
        message = "Do not deploy [SKIP CD]"
        skipped = repo.commit(MAIN, {"site/index.html": "skipped"}, parent=repo.base, message=message)
        _push(bench, repo, secret, repo.base, skipped, [_commit(skipped, message, modified=["site/index.html"])])
        _no_deploy(bench, route)
        bench.step = "Create a second push with an ordinary commit followed by a skip marker"
        normal = repo.commit(MAIN, {"site/index.html": "mixed push"}, parent=skipped, message="Deploy")
        head = repo.commit(MAIN, {"docs/note.txt": "skipped note"}, parent=normal, message="[skip ci] Update notes")
        _push(bench, repo, secret, skipped, head, [_commit(normal, "Deploy", modified=["site/index.html"]),
                                                   _commit(head, "[skip ci] Update notes", modified=["docs/note.txt"])])
        _deployed(bench, route, head)
        _container(bench, route, 0, "mixed push")
        _no_deploy(bench, route, head)


def test_PRPV_09(bench):
    """Ignore a signed push to a different branch and deploy the configured branch."""
    with _repository(bench) as repo:
        route, secret = _application(bench, repo, provider="gitlab")
        bench.step = "Publish a real commit on a branch the application does not track"
        branch = "release/next"
        other = repo.commit(f"refs/heads/{branch}", {"site/index.html": "other branch"}, parent=repo.base)
        _push(bench, repo, secret, repo.base, other, [_commit(other, "Update fixture", modified=["site/index.html"])],
              branch=branch, provider="gitlab")
        _no_deploy(bench, route)
        bench.step = "Publish a different commit on the configured main branch"
        main = repo.commit(MAIN, {"site/index.html": "main branch"}, parent=repo.base)
        _push(bench, repo, secret, repo.base, main, [_commit(main, "Update fixture", modified=["site/index.html"])],
              provider="gitlab")
        _deployed(bench, route, main)
        _container(bench, route, 0, "main branch")
        _no_deploy(bench, route, main)


def test_PRPV_10(bench):
    """Deploy a manual GitHub preview when the pull request changes a watched path."""
    with _repository(bench) as repo:
        route, secret = _application(bench, repo, watch_paths="site/**")
        bench.step = "Publish a pull request whose Git diff changes a watched file"
        sha = repo.pull("preview of watched change")
        _pr(bench, repo, secret, "opened", sha)
        _deployed(bench, route, sha, 1)
        _container(bench, route, 1, "preview of watched change")
