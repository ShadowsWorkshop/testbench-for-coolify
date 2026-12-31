"""Manual webhooks of GitLab, Gitea and Bitbucket, using local Git refs."""
from contextlib import contextmanager
import hmac
import json
import time
from uuid import uuid4

import httpx

from ..bench import BASE, CheckFailed, check
from .test_previews import MAIN, _application, _closed, _commit, _history, _repository, _rows, _wait

CASE_BUDGET = 100


@contextmanager
def _case(bench):
    """Give each case its own time limit for the shared preview helpers."""
    bench.preview_deadline = time.monotonic() + CASE_BUDGET
    with _repository(bench) as repo:
        yield repo


def _deliver(bench, provider, secret, event, payload):
    body = json.dumps(payload, separators=(",", ":")).encode()
    signature = "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex()
    headers = {"Content-Type": "application/json"} | {
        "gitlab": {"X-Gitlab-Event": event, "X-Gitlab-Event-UUID": str(uuid4()), "X-Gitlab-Token": secret},
        "gitea": {"X-Gitea-Event": event, "X-Gitea-Delivery": str(uuid4()), "X-Hub-Signature-256": signature},
        "bitbucket": {"X-Event-Key": event, "X-Request-UUID": str(uuid4()), "X-Hub-Signature": signature},
    }[provider]
    try:
        response = httpx.post(f"{BASE}/webhooks/source/{provider}/events/manual", content=body,
                              headers=headers, trust_env=False, timeout=10)
    except httpx.TransportError:
        raise CheckFailed("The manual webhook did not return an HTTP response") from None
    check(response.status_code == 200, f"The manual webhook returned HTTP {response.status_code}")


def _merge_request(bench, repo, secret, action, sha, state="opened"):
    bench.step = f"Deliver the GitLab merge request {action} event"
    _deliver(bench, "gitlab", secret, "Merge Request Hook", dict(
        object_kind="merge_request", project={"id": 517, "path_with_namespace": repo.full_name},
        object_attributes=dict(
            iid=1, action=action, state=state, title="Update fixture", source_branch="preview-1",
            target_branch="main", source_project_id=517, target_project_id=517,
            url=f"http://fixture.example.test/{repo.full_name}/-/merge_requests/1",
            last_commit={"id": sha, "message": "Update fixture"})))


def _gitlab_push(bench, repo, secret, before, after, commits, total):
    bench.step = "Deliver the GitLab push event"
    _deliver(bench, "gitlab", secret, "Push Hook", dict(
        object_kind="push", event_name="push", ref=MAIN, before=before, after=after, checkout_sha=after,
        project={"id": 517, "path_with_namespace": repo.full_name}, commits=commits,
        total_commits_count=total))


def _queued(bench, route, sha):
    bench.step = "Find a deployment for the pushed commit"
    _wait(bench, lambda: any(row.get("commit") == sha and row.get("status") != "skipped"
                             for row in _history(bench, route)), "a deployment record for the pushed commit")


def _preview_rows(bench, route):
    return [row for row in _history(bench, route) if int(row.get("pull_request_id") or 0) == 1]


def _first_preview_ended(bench, route):
    bench.step = "Wait for the first preview deployment to end"

    def ended():
        rows = _preview_rows(bench, route)
        return rows and all(row["status"] not in ("queued", "in_progress", "pending") for row in rows)

    _wait(bench, ended, "the first preview deployment to end", 60)
    return len(_preview_rows(bench, route))


def _hidden(count, message):
    """Commit entries for the part of a push that the provider lists."""
    return [_commit(f"{index:040x}", message, modified=["docs/note.txt"]) for index in range(1, count + 1)]


def test_PRGW_01(bench):
    """Keep a closed GitLab merge request without a preview after its text is edited."""
    with _case(bench) as repo:
        route, secret = _application(bench, repo, provider="gitlab")
        sha = repo.pull("merge request")
        repo.git("update-ref", "refs/merge-requests/1/head", sha)
        repo.git("update-server-info")
        _merge_request(bench, repo, secret, "open", sha)
        bench.step = "Wait for the preview record"
        _wait(bench, lambda: _rows(bench, route), "the preview record")
        _merge_request(bench, repo, secret, "close", sha, state="closed")
        _closed(bench, route, 1)
        _merge_request(bench, repo, secret, "update", sha, state="closed")
        bench.step = "Check that the closed merge request has no preview"
        check(not _rows(bench, route), "Editing a closed merge request created a preview again")


def test_PRGW_02(bench):
    """Do not redeploy a GitLab preview when only the merge request text changes."""
    with _case(bench) as repo:
        route, secret = _application(bench, repo, provider="gitlab")
        sha = repo.pull("merge request")
        repo.git("update-ref", "refs/merge-requests/1/head", sha)
        repo.git("update-server-info")
        _merge_request(bench, repo, secret, "open", sha)
        before = _first_preview_ended(bench, route)
        # GitLab sends oldrev with an update only when commits changed.
        _merge_request(bench, repo, secret, "update", sha)
        bench.step = "Count the preview deployments"
        check(len(_preview_rows(bench, route)) == before, "A text edit queued another preview deployment")


def test_PRGW_03(bench):
    """Deploy a Gitea push when its shortened commit list omits the watched change."""
    with _case(bench) as repo:
        route, secret = _application(bench, repo, provider="gitea", watch_paths="site/**")
        sha = repo.commit(MAIN, {"site/index.html": "watched change"}, parent=repo.base)
        bench.step = "Deliver a push that lists 5 of 6 commits"
        _deliver(bench, "gitea", secret, "push", dict(
            ref=MAIN, before=repo.base, after=sha, commits=_hidden(5, "Update docs"), total_commits=6,
            repository={"id": 517, "full_name": repo.full_name}))
        _queued(bench, route, sha)


def test_PRGW_04(bench):
    """Deploy a force push that moves a watched branch back to an older commit."""
    with _case(bench) as repo:
        route, secret = _application(bench, repo, provider="gitlab", watch_paths="site/**")
        newer = repo.commit(MAIN, {"site/index.html": "newer"}, parent=repo.base)
        repo.git("update-ref", MAIN, repo.base)
        repo.git("update-server-info")
        # A push that only removes commits lists no commit.
        _gitlab_push(bench, repo, secret, newer, repo.base, [], 0)
        _queued(bench, route, repo.base)


def test_PRGW_05(bench):
    """Deploy a long GitLab push when only the listed commits ask to skip."""
    with _case(bench) as repo:
        route, secret = _application(bench, repo, provider="gitlab")
        sha = repo.commit(MAIN, {"site/index.html": "unlisted change"}, parent=repo.base)
        _gitlab_push(bench, repo, secret, repo.base, sha, _hidden(20, "[skip ci] Update docs"), 21)
        _queued(bench, route, sha)


def test_PRGW_06(bench):
    """Do not redeploy a Bitbucket preview when only the pull request title changes."""
    with _case(bench) as repo:
        route, secret = _application(bench, repo, provider="bitbucket")
        sha = repo.pull("data center pull request")
        repository = {"id": 517, "slug": repo.slug, "project": {"key": "fixtures"}}

        def event(key, title):
            bench.step = "Deliver a Bitbucket pull request event"
            _deliver(bench, "bitbucket", secret, key, dict(eventKey=key, pullRequest=dict(
                id=1, title=title,
                fromRef=dict(displayId="preview-1", latestCommit=sha, repository=repository),
                toRef=dict(displayId="main", repository=repository))))

        event("pr:opened", "Update fixture")
        before = _first_preview_ended(bench, route)
        event("pr:modified", "Update the fixture")
        bench.step = "Count the preview deployments"
        check(len(_preview_rows(bench, route)) == before, "A title edit queued another preview deployment")
