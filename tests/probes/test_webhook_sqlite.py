"""Compare webhook responses and their saved effects on both Go databases."""
from contextlib import contextmanager
import hmac
import json
import os
import re
import secrets
import subprocess
import time
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest

from ..bench import BASE, EMAIL, CheckFailed, check, name, wait
from ..running import host
from .test_connections import _gitlab_payload
from .test_git_sources import PORT as GIT_API_PORT, SCRIPT as GIT_API_SCRIPT
from .test_git_webhooks import CASE_BUDGET, _queued
from .test_previews import IMAGE, _application, _closed, _commit, _docker, _history, _repository, _rows, _wait

NEUTRAL = [{"status": "failed", "message": "No matching application or invalid signature."}]
WEBHOOKS = "/webhooks/source"
PR_URL = "http://fixture.example.test/pull/1"


@contextmanager
def _repo(bench):
    bench.preview_deadline = time.monotonic() + CASE_BUDGET
    with _repository(bench, keep_sqlite=True) as repo:
        yield repo


def _request(method, path, status=200, **options):
    try:
        response = httpx.request(method, BASE + path, timeout=10, trust_env=False, **options)
    except httpx.TransportError:
        raise CheckFailed("The route did not return an HTTP response") from None
    check(response.status_code == status, f"Expected HTTP {status}, got HTTP {response.status_code}")
    return response


def _delivery(provider, event, secret, payload, app_id=None):
    body = json.dumps(payload, separators=(",", ":")).encode()
    signature = "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex()
    delivery = str(uuid4())
    wire = provider.split("-")[0]
    headers = {"Content-Type": "application/json"} | {
        "github": {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery, "X-Hub-Signature-256": signature},
        "gitlab": {"X-Gitlab-Event": event, "X-Gitlab-Event-UUID": delivery, "X-Gitlab-Token": secret},
        "gitea": {"X-Gitea-Event": event, "X-Gitea-Delivery": delivery, "X-Hub-Signature-256": signature},
        "bitbucket": {"X-Event-Key": event, "X-Request-UUID": delivery, "X-Hub-Signature": signature},
    }[wire]
    suffix = "/manual"
    if app_id is not None:
        suffix = ""
        headers["X-GitHub-Hook-Installation-Target-Id"] = str(app_id)
    path = f"{WEBHOOKS}/{wire}/events{suffix}"
    return path, {"content": body, "headers": headers}


def _send(bench, provider, event, secret, payload, app_id=None):
    bench.step = f"Deliver {provider} {event}"
    path, options = _delivery(provider, event, secret, payload, app_id)
    return _request("POST", path, **options)


def _message(response, expected):
    check(expected in response.text, "The webhook returned an unexpected message")


def _test_delivery(bench, provider):
    event = {"github": "ping", "gitlab": "System Hook", "gitea": "ping",
             "bitbucket-cloud": "diagnostics:ping", "bitbucket-center": "diagnostics:ping"}[provider]
    expected = {"github": "pong", "gitlab": "Event not allowed", "gitea": "pong",
                "bitbucket-cloud": "Event not handled", "bitbucket-center": "Event not handled"}[provider]
    _message(_send(bench, provider, event, "fixture", {}), expected)


def _push_payload(provider, repo, sha, *, ref="refs/heads/main", deleted=False, message="Update fixture",
                  file="site/index.html"):
    commits = [] if deleted else [_commit(sha, message, modified=[file])]
    repository = {"id": 517, "full_name": repo.full_name}
    kind = "tag" if ref.startswith("refs/tags/") else "branch"
    branch = ref.split("/", 2)[2]
    if provider == "bitbucket-cloud":
        change = None if deleted else {"type": kind, "name": branch, "target": {"hash": sha}}
        return "repo:push", dict(repository=repository, push={"changes": [{"new": change, "commits": commits}]})
    if provider == "bitbucket-center":
        return "repo:refs_changed", dict(repository=repository, commits=commits, changes=[{
            "ref": {"id": ref, "displayId": branch, "type": kind.upper()},
            "type": "DELETE" if deleted else "UPDATE", "fromHash": repo.base, "toHash": sha}])
    payload = dict(ref=ref, before=repo.base, after=sha, commits=commits)
    if provider == "gitlab":
        event = "tag_push" if kind == "tag" else "push"
        return ("Tag Push Hook" if event == "tag_push" else "Push Hook",
                payload | dict(object_kind=event, event_name=event, checkout_sha=None if deleted else sha,
                               project={"id": 517, "path_with_namespace": repo.full_name},
                               total_commits_count=len(commits)))
    return "push", payload | dict(repository=repository, deleted=deleted, size=len(commits),
                                  distinct_size=len(commits), head_commit=None if deleted else commits[0])


def _manual_push(bench, provider, scenario):
    with _repo(bench) as repo:
        route, secret = _application(bench, repo, provider.split("-")[0])
        ref = {"other": "refs/heads/other", "tag": "refs/tags/v1"}.get(scenario, "refs/heads/main")
        deleted = scenario == "deleted"
        sha = "0" * 40 if deleted else repo.commit(ref, {"site/index.html": scenario}, repo.base)
        event, payload = _push_payload(provider, repo, sha, ref=ref, deleted=deleted)
        if scenario == "wrong":
            secret = "different-fixture-secret"
        response = _send(bench, provider, event, secret, payload)
        if scenario == "main":
            _queued(bench, route, sha)
            return
        if scenario in ("other", "wrong"):
            check(response.json() == NEUTRAL, "The webhook did not return the standard refusal")
        else:
            if provider == "bitbucket-center":
                expected = "Ref change is not a branch push update"
            elif provider == "bitbucket-cloud" or scenario == "tag" and provider != "gitlab":
                expected = "No branch found"
            elif scenario == "tag":
                expected = "Event not allowed"
            else:
                expected = "Branch deleted"
            _message(response, expected)
        check(not _history(bench, route), "The ignored push created a deployment")


def _pull_payload(provider, repo_name, sha, action, repository_id=517):
    repository = {"id": repository_id, "full_name": repo_name}
    if provider == "gitlab":
        verb = {"open": "open", "update": "update", "close": "close", "merge": "merge"}[action]
        state = {"close": "closed", "merge": "merged"}.get(action, "opened")
        return "Merge Request Hook", dict(object_kind="merge_request",
            project={"id": repository_id, "path_with_namespace": repo_name},
            object_attributes=dict(iid=1, action=verb, state=state, title="Update fixture",
                source_branch="preview-1", target_branch="main", source_project_id=repository_id,
                target_project_id=repository_id, url=PR_URL, last_commit={"id": sha, "message": "Update fixture"}))
    if provider == "bitbucket-cloud":
        repository["uuid"] = "{fixture-repository}"
        verb = {"open": "created", "update": "updated", "close": "rejected", "merge": "fulfilled"}[action]
        return f"pullrequest:{verb}", dict(repository=repository, pullrequest=dict(
            id=1, title="Update fixture", links={"html": {"href": PR_URL}},
            source=dict(branch={"name": "preview-1"}, commit={"hash": sha}, repository=repository),
            destination=dict(branch={"name": "main"}, repository=repository)))
    if provider == "bitbucket-center":
        verb = {"open": "opened", "update": "from_ref_updated", "close": "declined",
                "merge": "merged", "modify": "modified", "delete": "deleted"}[action]
        return f"pr:{verb}", dict(repository=repository, pullRequest=dict(
            id=1, title="Update fixture", links={"self": [{"href": PR_URL}]},
            fromRef=dict(displayId="preview-1", latestCommit=sha, repository=repository),
            toRef=dict(displayId="main", repository=repository)))
    verb = {"open": "opened", "update": "synchronized" if provider == "gitea" else "synchronize",
            "close": "closed", "merge": "closed"}[action]
    return "pull_request", dict(action=verb, number=1, repository=repository, pull_request=dict(
        number=1, html_url=PR_URL, title="Update fixture", merged=action == "merge",
        head=dict(ref="preview-1", sha=sha, repo=repository), base=dict(ref="main", repo=repository)))


def _has_preview(bench, route):
    return any(int(row["pull_request_id"]) == 1 for row in _rows(bench, route))


def _seed_preview(bench, route, provider="github", sha=None):
    bench.step = "Create a preview record before the webhook"
    response = bench.http.post(f"{route}/previews", json={
        "pull_request_id": 1, "pull_request_html_url": PR_URL, "instant_deploy": False,
        "git_type": provider, "commit": sha})
    check(response.status_code == 201, f"Creating the preview returned HTTP {response.status_code}")
    check(_has_preview(bench, route), "The setup did not save the preview")


def _check_pull(bench, route, sha, action):
    if action in ("close", "merge", "delete"):
        _closed(bench, route, 1)
        return
    bench.step = "Find the preview and its deployment"
    _wait(bench, lambda: _has_preview(bench, route) and any(
        int(row.get("pull_request_id") or 0) == 1 and row.get("commit") == sha and row.get("status") != "skipped"
        for row in _history(bench, route)), "a deployment for the pull request commit", 25)


def _manual_pull(bench, provider, action):
    with _repo(bench) as repo:
        route, secret = _application(bench, repo, provider.split("-")[0])
        sha = repo.pull("Pull request fixture")
        if action != "open":
            _seed_preview(bench, route, provider.split("-")[0], sha)
        repo.git("update-ref", "refs/merge-requests/1/head", sha)
        repo.git("update-server-info")
        event, payload = _pull_payload(provider, repo.full_name, sha, action)
        _send(bench, provider, event, secret, payload)
        _check_pull(bench, route, sha, action)


def _filtered_push(bench, scenario):
    with _repo(bench) as repo:
        settings = {"watch_paths": "site/**"} if scenario.startswith("watch") else {}
        route, secret = _application(bench, repo, **settings)
        routes = [route]
        if scenario == "multiple":
            other, _ = _application(bench, repo, manual_webhook_secret_github=secret)
            routes.append(other)
        file = "docs/note.txt" if scenario == "watch-miss" else "site/index.html"
        message = f"Update fixture [{scenario}]" if scenario.startswith("skip") else "Update fixture"
        sha = repo.commit("refs/heads/main", {file: scenario}, repo.base, message)
        event, payload = _push_payload("github", repo, sha, file=file, message=message)
        response = _send(bench, "github", event, secret, payload)
        if scenario in ("watch-hit", "multiple"):
            for target in routes:
                _queued(bench, target, sha)
        else:
            _message(response, "do not match watch paths" if scenario == "watch-miss" else "Skipping deployment")
            check(not _history(bench, route), "The filtered push created a deployment")


# Keep the shared API responses and add the two reads made by the permissions job.
GIT_API_WITH_PERMISSIONS = GIT_API_SCRIPT.replace(
    'h.ThreadingHTTPServer(("", 8090), Api).serve_forever()',
    '''class WebhookApi(Api):
    def do_GET(self):
        if self.path == "/app":
            self.send(200, {"permissions": {"contents": "read", "pull_requests": "write"}, "events": ["push"]})
        elif self.path == "/app/installations/1":
            self.send(200, {"permissions": {"deployments": "write"}, "account": {"login": "webhook-fixture"}})
        else:
            super().do_GET()

h.ThreadingHTTPServer(("", 8090), WebhookApi).serve_forever()''',
)


@contextmanager
def _git_api(bench):
    host(bench)
    network = name()
    bench.step = "Start the fake Git API on an internal network"
    _docker("network", "create", "--internal", network)
    try:
        _docker("run", "-d", "--name", network, "--network", network, IMAGE, "python", "-c", GIT_API_WITH_PERMISSIONS)
        _docker("network", "connect", network, "coolify")
        try:
            address = _docker("container", "inspect", "-f",
                              '{{(index .NetworkSettings.Networks "' + network + '").IPAddress}}', network)
            url = f"http://{address}:{GIT_API_PORT}"

            def ready():
                probe = f"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{GIT_API_PORT}/installation/repositories')"
                try:
                    _docker("exec", network, "python", "-c", probe)
                except CheckFailed:
                    return False
                return True

            wait(ready, "the fake Git API", 10)
            yield url
        finally:
            _docker("network", "disconnect", network, "coolify")
    finally:
        if _docker("ps", "-aq", "--filter", "name=^/" + network + "$"):
            _docker("rm", "-f", network)
        _docker("network", "rm", network)


@contextmanager
def _github_app(bench, installation=1):
    with _git_api(bench) as url:
        secret = secrets.token_hex(24)
        app_id = secrets.randbelow(10**8) + 1
        bench.step = "Create the fixture GitHub App"
        pem = subprocess.check_output(["openssl", "genrsa", "2048"], text=True,
                                      timeout=10, stderr=subprocess.DEVNULL)
        key = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": pem})["uuid"]
        source = bench.api("POST", "github-apps", 201, dict(
            name=name(), html_url=url, api_url=url, app_id=app_id, installation_id=installation,
            client_id="fixture-client", client_secret=secrets.token_hex(16), webhook_secret=secret,
            private_key_uuid=key))
        yield source, app_id, secret


def _github_target(bench, source):
    project = bench.project()
    bench.step = "Create an application linked to the fixture GitHub App"
    app = bench.api("POST", "applications/private-github-app", 201, {
        "project_uuid": project, "environment_name": "production", "server_uuid": bench.server,
        "name": name(), "github_app_uuid": source["uuid"], "git_repository": "bench/webhook",
        "git_branch": "main", "build_pack": "dockerfile", "ports_exposes": "80",
        "autogenerate_domain": False, "instant_deploy": False,
        "is_auto_deploy_enabled": True, "is_preview_deployments_enabled": True})["uuid"]
    return f"applications/{app}"


def _github_push(bench, branch="main", wrong=False):
    bench.preview_deadline = time.monotonic() + CASE_BUDGET
    with _github_app(bench) as (source, app_id, secret):
        route = _github_target(bench, source)
        sha = secrets.token_hex(20)
        payload = dict(installation={"id": 1}, repository={"id": 77, "full_name": "bench/webhook"},
            ref=f"refs/heads/{branch}", before="1" * 40, after=sha,
            commits=[_commit(sha, "Update fixture", modified=["site/index.html"])])
        response = _send(bench, "github", "push", "wrong-fixture-secret" if wrong else secret, payload, app_id)
        if wrong or branch != "main":
            _message(response, "Invalid signature." if wrong else "No applications found")
            check(not _history(bench, route), "The rejected GitHub App push created a deployment")
        else:
            _queued(bench, route, sha)


def _github_pull(bench, action):
    bench.preview_deadline = time.monotonic() + CASE_BUDGET
    with _github_app(bench) as (source, app_id, secret):
        route = _github_target(bench, source)
        sha = secrets.token_hex(20)
        if action != "open":
            _seed_preview(bench, route, sha=sha)
        event, payload = _pull_payload("github", "bench/webhook", sha, action, repository_id=77)
        response = _send(bench, "github", event, secret, payload | {"installation": {"id": 1}}, app_id)
        _message(response, "processing queued")
        _check_pull(bench, route, sha, action)


def _github_installation(bench, event):
    with _github_app(bench) as (source, app_id, secret):
        action = "created" if event == "installation" else "added"
        response = _send(bench, "github", event, secret, dict(action=action, installation={"id": 1}), app_id)
        _message(response, "cool")
        rows = bench.api("GET", "github-apps")
        check(any(row["id"] == source["id"] and int(row["installation_id"]) == 1 for row in rows),
              "The GitHub App installation no longer matches the fixture")


def _deploy_api(bench, method, target):
    with _repo(bench) as repo:
        route, _ = _application(bench, repo)
        app = route.split("/")[1]
        fields = {"uuid": app}
        if target == "tag":
            tag = name()
            response = bench.http.post(f"{route}/tags", json={"tag_name": tag})
            check(response.status_code in (200, 201), f"Adding the tag returned HTTP {response.status_code}")
            fields = {"tag": tag}
        if target == "pr":
            sha = repo.pull("Deploy API preview")
            _seed_preview(bench, route, sha=sha)
            fields["pull_request_id"] = 1
        bench.step = f"Call {method} deploy by {target}"
        if method == "GET":
            response = bench.http.get("deploy", params=fields)
            check(response.status_code == 405, f"Expected HTTP 405, got HTTP {response.status_code}")
            check(response.headers.get("allow") == "POST", "The deploy route did not direct callers to POST")
            check(not _history(bench, route), "GET created a deployment")
            return
        reply = bench.api("POST", "deploy", 200, fields)
        details = reply.get("details" if target == "tag" else "deployments", [])
        ids = {row.get("deployment_uuid") for row in details if row.get("resource_uuid") == app}
        check(len(ids) == 1 and None not in ids, "The deploy route did not return one deployment for the application")
        _wait(bench, lambda: any(row.get("deployment_uuid") in ids and row.get("status") != "skipped" and
                                 int(row.get("pull_request_id") or 0) == (1 if target == "pr" else 0)
                                 for row in _history(bench, route)), "the saved deployment")


def test_PRWS_01(bench):
    """Check the GitHub manual test delivery."""
    _test_delivery(bench, "github")


def test_PRWS_02(bench):
    """Queue a push to the application branch on the GitHub manual webhook."""
    _manual_push(bench, "github", "main")


def test_PRWS_03(bench):
    """Ignore a push to another branch on the GitHub manual webhook."""
    _manual_push(bench, "github", "other")


def test_PRWS_04(bench):
    """Ignore a deleted branch on the GitHub manual webhook."""
    _manual_push(bench, "github", "deleted")


def test_PRWS_05(bench):
    """Ignore a tag on the GitHub manual webhook."""
    _manual_push(bench, "github", "tag")


def test_PRWS_06(bench):
    """Refuse a wrong signature on the GitHub manual webhook."""
    _manual_push(bench, "github", "wrong")


def test_PRWS_07(bench):
    """Open a preview on the GitHub manual webhook."""
    _manual_pull(bench, "github", "open")


def test_PRWS_08(bench):
    """Update a preview on the GitHub manual webhook."""
    _manual_pull(bench, "github", "update")


def test_PRWS_09(bench):
    """Remove a closed preview on the GitHub manual webhook."""
    _manual_pull(bench, "github", "close")


def test_PRWS_10(bench):
    """Remove a merged preview on the GitHub manual webhook."""
    _manual_pull(bench, "github", "merge")


def test_PRWS_11(bench):
    """Check the GitLab manual test delivery."""
    _test_delivery(bench, "gitlab")


def test_PRWS_12(bench):
    """Queue a push to the application branch on the GitLab manual webhook."""
    _manual_push(bench, "gitlab", "main")


def test_PRWS_13(bench):
    """Ignore a push to another branch on the GitLab manual webhook."""
    _manual_push(bench, "gitlab", "other")


def test_PRWS_14(bench):
    """Ignore a deleted branch on the GitLab manual webhook."""
    _manual_push(bench, "gitlab", "deleted")


def test_PRWS_15(bench):
    """Ignore a tag on the GitLab manual webhook."""
    _manual_push(bench, "gitlab", "tag")


def test_PRWS_16(bench):
    """Refuse a wrong signature on the GitLab manual webhook."""
    _manual_push(bench, "gitlab", "wrong")


def test_PRWS_17(bench):
    """Open a preview on the GitLab manual webhook."""
    _manual_pull(bench, "gitlab", "open")


def test_PRWS_18(bench):
    """Update a preview on the GitLab manual webhook."""
    _manual_pull(bench, "gitlab", "update")


def test_PRWS_19(bench):
    """Remove a closed preview on the GitLab manual webhook."""
    _manual_pull(bench, "gitlab", "close")


def test_PRWS_20(bench):
    """Remove a merged preview on the GitLab manual webhook."""
    _manual_pull(bench, "gitlab", "merge")


def test_PRWS_21(bench):
    """Check the Gitea manual test delivery."""
    _test_delivery(bench, "gitea")


def test_PRWS_22(bench):
    """Queue a push to the application branch on the Gitea manual webhook."""
    _manual_push(bench, "gitea", "main")


def test_PRWS_23(bench):
    """Ignore a push to another branch on the Gitea manual webhook."""
    _manual_push(bench, "gitea", "other")


def test_PRWS_24(bench):
    """Ignore a deleted branch on the Gitea manual webhook."""
    _manual_push(bench, "gitea", "deleted")


def test_PRWS_25(bench):
    """Ignore a tag on the Gitea manual webhook."""
    _manual_push(bench, "gitea", "tag")


def test_PRWS_26(bench):
    """Refuse a wrong signature on the Gitea manual webhook."""
    _manual_push(bench, "gitea", "wrong")


def test_PRWS_27(bench):
    """Open a preview on the Gitea manual webhook."""
    _manual_pull(bench, "gitea", "open")


def test_PRWS_28(bench):
    """Update a preview on the Gitea manual webhook."""
    _manual_pull(bench, "gitea", "update")


def test_PRWS_29(bench):
    """Remove a closed preview on the Gitea manual webhook."""
    _manual_pull(bench, "gitea", "close")


def test_PRWS_30(bench):
    """Remove a merged preview on the Gitea manual webhook."""
    _manual_pull(bench, "gitea", "merge")


def test_PRWS_31(bench):
    """Check the Bitbucket Cloud manual test delivery."""
    _test_delivery(bench, "bitbucket-cloud")


def test_PRWS_32(bench):
    """Queue a push to the application branch on the Bitbucket Cloud manual webhook."""
    _manual_push(bench, "bitbucket-cloud", "main")


def test_PRWS_33(bench):
    """Ignore a push to another branch on the Bitbucket Cloud manual webhook."""
    _manual_push(bench, "bitbucket-cloud", "other")


def test_PRWS_34(bench):
    """Ignore a deleted branch on the Bitbucket Cloud manual webhook."""
    _manual_push(bench, "bitbucket-cloud", "deleted")


def test_PRWS_35(bench):
    """Ignore a tag on the Bitbucket Cloud manual webhook."""
    _manual_push(bench, "bitbucket-cloud", "tag")


def test_PRWS_36(bench):
    """Refuse a wrong signature on the Bitbucket Cloud manual webhook."""
    _manual_push(bench, "bitbucket-cloud", "wrong")


def test_PRWS_37(bench):
    """Open a preview on the Bitbucket Cloud manual webhook."""
    _manual_pull(bench, "bitbucket-cloud", "open")


def test_PRWS_38(bench):
    """Update a preview on the Bitbucket Cloud manual webhook."""
    _manual_pull(bench, "bitbucket-cloud", "update")


def test_PRWS_39(bench):
    """Remove a closed preview on the Bitbucket Cloud manual webhook."""
    _manual_pull(bench, "bitbucket-cloud", "close")


def test_PRWS_40(bench):
    """Remove a merged preview on the Bitbucket Cloud manual webhook."""
    _manual_pull(bench, "bitbucket-cloud", "merge")


def test_PRWS_41(bench):
    """Check the Bitbucket Data Center manual test delivery."""
    _test_delivery(bench, "bitbucket-center")


def test_PRWS_42(bench):
    """Queue a push to the application branch on the Bitbucket Data Center manual webhook."""
    _manual_push(bench, "bitbucket-center", "main")


def test_PRWS_43(bench):
    """Ignore a push to another branch on the Bitbucket Data Center manual webhook."""
    _manual_push(bench, "bitbucket-center", "other")


def test_PRWS_44(bench):
    """Ignore a deleted branch on the Bitbucket Data Center manual webhook."""
    _manual_push(bench, "bitbucket-center", "deleted")


def test_PRWS_45(bench):
    """Ignore a tag on the Bitbucket Data Center manual webhook."""
    _manual_push(bench, "bitbucket-center", "tag")


def test_PRWS_46(bench):
    """Refuse a wrong signature on the Bitbucket Data Center manual webhook."""
    _manual_push(bench, "bitbucket-center", "wrong")


def test_PRWS_47(bench):
    """Open a preview on the Bitbucket Data Center manual webhook."""
    _manual_pull(bench, "bitbucket-center", "open")


def test_PRWS_48(bench):
    """Update a preview on the Bitbucket Data Center manual webhook."""
    _manual_pull(bench, "bitbucket-center", "update")


def test_PRWS_49(bench):
    """Remove a closed preview on the Bitbucket Data Center manual webhook."""
    _manual_pull(bench, "bitbucket-center", "close")


def test_PRWS_50(bench):
    """Remove a merged preview on the Bitbucket Data Center manual webhook."""
    _manual_pull(bench, "bitbucket-center", "merge")


def test_PRWS_51(bench):
    """Queue a push that matches watch paths."""
    _filtered_push(bench, "watch-hit")


def test_PRWS_52(bench):
    """Skip a push outside watch paths."""
    _filtered_push(bench, "watch-miss")


def test_PRWS_53(bench):
    """Skip a push marked skip ci."""
    _filtered_push(bench, "skip ci")


def test_PRWS_54(bench):
    """Skip a push marked skip cd."""
    _filtered_push(bench, "skip cd")


def test_PRWS_55(bench):
    """Queue a push for both applications on the same repository."""
    _filtered_push(bench, "multiple")


def test_PRWS_56(bench):
    """Count identical manual webhook failures once."""
    with _repo(bench) as repo:
        secret = secrets.token_hex(8)
        route, _ = _application(bench, repo, manual_webhook_secret_github=secret)
        sha = repo.commit("refs/heads/main", {"site/index.html": "Repeated delivery"}, repo.base)
        event, payload = _push_payload("github", repo, sha)
        path, options = _delivery("github", event, "wrong-fixture-secret", payload)
        bench.step = "Repeat the same refused delivery within one rate window"
        with httpx.Client(base_url=BASE, timeout=3, trust_env=False) as client:
            started = time.monotonic()
            for _ in range(31):
                response = client.post(path, **options)
                check(response.status_code == 200, f"Repeated delivery returned HTTP {response.status_code}")
                check(response.json() == NEUTRAL, "The repeated delivery changed the refusal")
        check(time.monotonic() - started < 60, "The repeated deliveries crossed the rate window")
        check(not _history(bench, route), "A repeated refused delivery created a deployment")
        _send(bench, "github", event, secret, payload)
        _queued(bench, route, sha)


def test_PRWS_57(bench):
    """Plan a new coolify.json revision after a signed push."""
    with _repo(bench) as repo:
        project = bench.project()
        title = bench.api("GET", f"projects/{project}")["name"]
        def config(image):
            return json.dumps({"version": 1, "resources": {"web": {
                "type": "application", "build": {"pack": "dockerimage"},
                "image": {"name": "localhost:5000/testbench", "tag": image}, "ports": {"exposes": "8080"}}},
                "environments": {"production": {"branch": "main"}}})
        repo.commit("refs/heads/main", {"coolify.json": config("first")}, repo.base)
        link = bench.api("POST", "config/links", 201, dict(project=title, environment="production", mode="git",
                         repository=repo.url, branch="main", source_type="public", server_uuid=bench.server,
                         auto_apply=False))
        route = f"config/links/{link['uuid']}/revisions"
        _wait(bench, lambda: bench.api("GET", route), "the initial config revision", 30)
        old = {row["uuid"] for row in bench.api("GET", route)}
        sha = repo.commit("refs/heads/main", {"coolify.json": config("second")}, repo.base)
        event, payload = _push_payload("github", repo, sha, file="coolify.json")
        _send(bench, "github", event, link["webhook_secret"], payload)
        bench.step = "Find the config revision for the pushed commit"
        _wait(bench, lambda: any(row["uuid"] not in old and row.get("commit_sha") == sha
                                 for row in bench.api("GET", route)), "the pushed config revision", 35)


def test_PRWS_58(bench):
    """Answer a GitHub App ping."""
    _message(_send(bench, "github", "ping", "fixture", {}, 1), "pong")


def test_PRWS_59(bench):
    """Queue a signed GitHub App push."""
    _github_push(bench)


def test_PRWS_60(bench):
    """Ignore a GitHub App push to another branch."""
    _github_push(bench, branch="other")


def test_PRWS_61(bench):
    """Ignore a GitHub App push with a wrong signature."""
    _github_push(bench, wrong=True)


def test_PRWS_62(bench):
    """Open a preview through the signed GitHub App route."""
    _github_pull(bench, "open")


def test_PRWS_63(bench):
    """Update a preview through the signed GitHub App route."""
    _github_pull(bench, "update")


def test_PRWS_64(bench):
    """Close a preview through the signed GitHub App route."""
    _github_pull(bench, "close")


def test_PRWS_65(bench):
    """Remove a merged preview through the signed GitHub App route."""
    _github_pull(bench, "merge")


def test_PRWS_66(bench):
    """Accept a signed GitHub App installation event."""
    _github_installation(bench, "installation")


def test_PRWS_67(bench):
    """Accept a signed GitHub App installation repositories event."""
    _github_installation(bench, "installation_repositories")


def test_PRWS_68(bench):
    """Ignore a signed GitHub workflow job with no matching runner."""
    with _github_app(bench) as (_, app_id, secret):
        response = _send(bench, "github", "workflow_job", secret, {
            "action": "queued", "installation": {"id": 1}, "workflow_job": {"id": 517, "labels": ["fixture"]}},
            app_id)
        _message(response, "No runner configuration matches the job labels")


def test_PRWS_69(bench):
    """Refuse a GET deploy by UUID."""
    _deploy_api(bench, "GET", "uuid")


def test_PRWS_70(bench):
    """Refuse a GET deploy by tag."""
    _deploy_api(bench, "GET", "tag")


def test_PRWS_71(bench):
    """Refuse a GET deploy by pull request."""
    _deploy_api(bench, "GET", "pr")


def test_PRWS_72(bench):
    """Queue a POST deploy by UUID."""
    _deploy_api(bench, "POST", "uuid")


def test_PRWS_73(bench):
    """Queue a POST deploy by tag."""
    _deploy_api(bench, "POST", "tag")


def test_PRWS_74(bench):
    """Queue a POST deploy by pull request."""
    _deploy_api(bench, "POST", "pr")


def test_PRWS_75(bench):
    """Refuse an unsigned Stripe event on a self-hosted instance."""
    bench.step = "Deliver a Stripe event without configured billing"
    response = _request("POST", "/webhooks/payments/stripe/events", 400, json={})
    _message(response, "Invalid signature.")


def test_PRWS_76(bench):
    """Refuse a Sentinel push without an agent token."""
    bench.step = "Deliver a Sentinel report without a token"
    response = _request("POST", "/api/v1/sentinel/push", 401, json={"containers": []})
    check(response.json().get("message") == "Unauthorized", "The Sentinel route did not refuse the missing token")


def test_PRWS_77(bench):
    """Refuse a GitLab App push without a webhook token."""
    bench.step = "Deliver a GitLab App push without a token"
    response = _request("POST", f"{WEBHOOKS}/gitlab/events", 401, json={"object_kind": "push"})
    _message(response, "Missing X-Gitlab-Token header")


def test_PRWS_78(bench):
    """Refuse a Gitea App push without a signature."""
    bench.step = "Deliver a Gitea App push without a signature"
    response = _request("POST", f"{WEBHOOKS}/gitea/events", 401, json={}, headers={"X-Gitea-Event": "push"})
    _message(response, "Missing webhook signature")


def test_PRWS_79(bench):
    """Deliver a modified Bitbucket Data Center pull request."""
    _manual_pull(bench, "bitbucket-center", "modify")


def test_PRWS_80(bench):
    """Remove a deleted Bitbucket Data Center preview."""
    _manual_pull(bench, "bitbucket-center", "delete")


@contextmanager
def _web_session(bench):
    bench.step = "Sign in to the local fixture web session"
    with httpx.Client(base_url=BASE, timeout=10, trust_env=False) as client:
        login = client.get("/login")
        check(login.status_code == 200, f"The login page returned HTTP {login.status_code}")
        csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', login.text)
        check(csrf is not None, "The login page did not provide a CSRF token")
        response = client.post("/login", data={
            "email": EMAIL, "password": os.environ["BENCH_PASSWORD"], "_token": csrf[1]})
        check(response.status_code in (302, 303), f"The fixture login returned HTTP {response.status_code}")
        landing = client.get("/")
        if landing.status_code == 302 and urlsplit(landing.headers.get("location", "")).path == "/onboarding":
            onboarding = client.get("/onboarding")
            check(onboarding.status_code == 200, f"Onboarding returned HTTP {onboarding.status_code}")
            csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', onboarding.text)
            check(csrf is not None, "Onboarding did not provide a CSRF token")
            skipped = client.post("/onboarding/skip", headers={"X-CSRF-TOKEN": csrf[1]}, json={})
            check(skipped.status_code in (302, 303), f"Skipping onboarding returned HTTP {skipped.status_code}")
            landing = client.get("/")
        if landing.status_code != 200:
            next_page = urlsplit(landing.headers.get("location", "")).path
            label = {"/login": "login", "/onboarding": "onboarding", "/verify-email": "email verification"}
            raise CheckFailed(f"The signed-in dashboard returned HTTP {landing.status_code} ({label.get(next_page, 'other')})")
        csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', landing.text)
        check(csrf is not None, "The dashboard did not provide a CSRF token")
        client.headers["X-CSRF-TOKEN"] = csrf[1]
        yield client


def _callback(bench, provider, operation, target, **params):
    with _web_session(bench) as client:
        bench.step = f"Handle the {provider} {operation} callback"
        response = client.get(f"{WEBHOOKS}/{provider}/{operation}", params=params)
        check(response.status_code == 302, f"The callback returned HTTP {response.status_code}")
        destination = urlsplit(response.headers.get("location", "")).path
        label = {"/": "dashboard", "/login": "login", "/sources": "sources", "/onboarding": "onboarding"}
        check(destination == target, f"The callback redirected to {label.get(destination, 'another page')}")


def test_PRWS_81(bench):
    """Return to the sources page for an expired GitHub manifest state."""
    _callback(bench, "github", "redirect", "/sources", code="fixture", state=uuid4().hex)


def test_PRWS_82(bench):
    """Open the existing source from a GitHub installation update callback."""
    installation = secrets.randbelow(10**8) + 2
    with _github_app(bench, installation) as (source, _, _):
        _callback(bench, "github", "install", f"/source/github/{source['uuid']}",
                  setup_action="update", installation_id=installation)


def test_PRWS_83(bench):
    """Return to the sources page for an expired GitLab OAuth state."""
    _callback(bench, "gitlab", "redirect", "/sources", code="fixture", state=uuid4().hex)


def test_PRWS_84(bench):
    """Return to the sources page for an expired Gitea OAuth state."""
    _callback(bench, "gitea", "redirect", "/sources", code="fixture", state=uuid4().hex)


def test_PRWS_85(bench):
    """Save the heartbeat from an authenticated Sentinel push."""
    host(bench)
    route = f"servers/{bench.server}"
    before = bench.api("GET", route)
    token = (before.get("settings") or {}).get("sentinel_token")
    if not token:
        pytest.skip("The runner server has no readable Sentinel agent token.")
    bench.step = "Wait for a distinct heartbeat timestamp"
    time.sleep(1.1)
    bench.step = "Deliver the authenticated Sentinel heartbeat"
    response = _request("POST", "/api/v1/sentinel/push", json={"containers": []},
                        headers={"Authorization": f"Bearer {token}"})
    check(response.json().get("message") == "ok", "The Sentinel push did not acknowledge the heartbeat")
    after = bench.api("GET", route).get("sentinel_updated_at")
    check(after and after != before.get("sentinel_updated_at"), "The server did not save a new Sentinel heartbeat")


def test_PRWS_86(bench):
    """Accept a GitLab App push for a repository with no application."""
    secret = secrets.token_hex(24)
    bench.step = "Create a GitLab App with a fixture webhook token"
    bench.api("POST", "gitlab-apps", 201, _gitlab_payload(webhook_token=secret))
    bench.step = "Deliver an authenticated GitLab App push"
    response = _request("POST", f"{WEBHOOKS}/gitlab/events",
                        headers={"X-Gitlab-Event": "Push Hook", "X-Gitlab-Token": secret},
                        json={"object_kind": "push", "ref": "refs/heads/main", "after": "1" * 40,
                              "project": {"id": 517, "path_with_namespace": "bench/webhook"}})
    check(response.json() == [], "The GitLab App push returned a deployment without a matching application")


def test_PRWS_87(bench):
    """Save new permissions after a signed GitHub App installation event."""
    with _github_app(bench) as (source, app_id, secret):
        response = _send(bench, "github", "installation", secret,
                         dict(action="new_permissions_accepted", installation={"id": 1}), app_id)
        _message(response, "cool")
        bench.step = "Find the permissions saved by the GitHub App job"
        wait(lambda: any(row["id"] == source["id"] and row.get("deployments") == "write"
                         and row.get("installation_account") == "webhook-fixture"
                         for row in bench.api("GET", "github-apps")), "the installation permissions", 25)



def test_PRWS_88(bench):
    """Accept a signed Gitea App push for a repository with no application."""
    with _git_api(bench) as url, _web_session(bench) as client:
        bench.step = "Create a Gitea App on the local fixture"
        title = name()
        response = client.post("/sources/gitea", json=dict(
            teamId=0, name=title, html_url=url, custom_user="git", custom_port=22, is_system_wide=False))
        check(response.status_code == 200, f"Creating the Gitea App returned HTTP {response.status_code}")
        bench.step = "Read the fixture Gitea App webhook secret"
        source = next((row for row in bench.api("GET", "gitea-apps") if row["name"] == title), {})
        secret = source.get("webhook_secret")
        check(bool(secret), "The Gitea App did not have a fixture webhook secret")
        bench.step = "Deliver an authenticated Gitea App push"
        path, options = _delivery("gitea", "push", secret, {
            "ref": "refs/heads/main", "after": "1" * 40, "repository": {"id": 517, "full_name": "bench/webhook"}})
        response = _request("POST", path.removesuffix("/manual"), **options)
        check(response.json() == [], "The Gitea App push returned a deployment without a matching application")
