"""Deploy local Git repositories with unusual refs and build layouts."""
import hashlib
import json
import os
import re
import subprocess
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import urlsplit

from ..bench import CheckFailed, check, wait
from ..deployment import queue
from ..running import host
from .test_builds import from_repo
from .test_compose_git import (
    COMPOSE, IMAGE, Repository, _deploy, _docker_reference, _git_head, _live_application,
    _live_marker, _parts, _publish, _raw_error, _stack_marker, _terminal, git, git_http, part,
    register, run_in, web,
)
from .test_git_webhooks import _case, _gitlab_push, _queued
from .test_page_forms import visit
from .test_previews import MAIN, _application, _commit, _history
from .test_queue import _force


def _branch(repo, branch, marker):
    git("-C", repo.checkout, "checkout", "-b", branch)
    (repo.checkout / COMPOSE).write_text(_stack_marker(marker), encoding="utf-8")
    git("-C", repo.checkout, "commit", "-am", f"Fixture release {marker}")
    git("-C", repo.checkout, "update-server-info")
    return _git_head(repo)


def _build_repo(bench, git_http, tmp_path, dockerfile, **files):
    return _publish(bench, git_http, tmp_path, {
        COMPOSE: "services:\n" + web("    build: .\n", image=False),
        "Dockerfile": f"FROM {IMAGE}\n" + dockerfile,
        **files,
    })


def _artifact(bench, app, expected):
    bench.step = "Read the build artifact from the running service"
    check(run_in(part(bench, app), "cat", "/artifact") == expected,
          "The Git build used different content")


def _commit_display(value):
    return value if isinstance(value, str) and re.fullmatch(r"HEAD|[0-9a-f]{7,64}", value) else "missing or invalid"


def _outcome(bench, deployment, label, timeout):
    markers = (
        "unable to prepare context", "failed to read dockerfile", "no such file or directory",
        "failed to solve", "failed to compute cache key", "not found", "Health check failed",
        "context must be a directory", "permission denied", "outside the repository",
        "process did not complete successfully", "secret build-input: not found",
        "Waiting for healthcheck to pass on the new container.", "Pulling & building required images.",
    )

    def done():
        row = bench.api("GET", f"deployments/{deployment}")
        return row if row["status"] not in ("queued", "pending", "in_progress") else None

    bench.step = label
    try:
        row = wait(done, label, timeout)
    except CheckFailed as exc:
        row = bench.api("GET", f"deployments/{deployment}")
        if row["status"] in ("queued", "pending", "in_progress"):
            logs = json.dumps(row.get("logs") or "").lower()
            hint = ", ".join(marker for marker in markers if marker.lower() in logs)
            raise CheckFailed(f"{label}: last state {row['status']} after {timeout}s. Log markers: {hint or 'none'}") from exc
    logs = json.dumps(row.get("logs") or "").lower()
    hint = ", ".join(marker for marker in markers if marker.lower() in logs)
    if row["status"] != "finished":
        error = _raw_error(row)
        line = f" Error line: {error}." if error else ""
        raise CheckFailed(f"{label}: deployment {row['status']}.{line} Log markers: {hint or 'none'}")
    return row


@contextmanager
def _smart_git(repo, git_http, *, lfs=None):
    directory, address = git_http
    gateway = urlsplit(address).hostname
    path = urlsplit(repo.url).path
    oid = hashlib.sha256(lfs).hexdigest() if lfs is not None else None

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, kind, body):
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if lfs is not None and self.path == f"/objects/{oid}":
                self.reply("application/octet-stream", lfs)
            else:
                self.git_reply()

        def do_POST(self):
            if lfs is not None and self.path == path + "/info/lfs/objects/batch":
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if request.get("operation") != "download" or [
                    item["oid"] for item in request.get("objects", [])
                ] != [oid]:
                    self.send_error(400)
                    return
                result = {"transfer": "basic", "objects": [{
                    "oid": oid, "size": len(lfs),
                    "actions": {"download": {"href": f"{origin}/objects/{oid}"}},
                }]}
                self.reply("application/vnd.git-lfs+json", json.dumps(result).encode())
            else:
                self.git_reply()

        def git_reply(self):
            url = urlsplit(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            result = subprocess.run(
                ["git", "http-backend"], input=self.rfile.read(length), capture_output=True,
                env={**os.environ, "GIT_PROJECT_ROOT": str(directory), "GIT_HTTP_EXPORT_ALL": "1",
                     "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                     "PATH_INFO": url.path, "QUERY_STRING": url.query, "REQUEST_METHOD": self.command,
                     "CONTENT_TYPE": self.headers.get("Content-Type", ""), "CONTENT_LENGTH": str(length),
                     "HTTP_GIT_PROTOCOL": self.headers.get("Git-Protocol", "")},
                timeout=25,
            )
            headers, separator, body = result.stdout.partition(b"\r\n\r\n")
            if not separator or result.returncode:
                self.send_error(500)
                return
            pairs = [line.decode().split(": ", 1) for line in headers.splitlines()]
            status = next((int(value.split()[0]) for key, value in pairs if key == "Status"), 200)
            self.send_response(status)
            for key, value in pairs:
                if key != "Status":
                    self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer((gateway, 0), Handler) as server:
        origin = f"http://{gateway}:{server.server_port}"
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        original = repo.url
        repo.url = origin + path
        try:
            yield
        finally:
            repo.url = original
            server.shutdown()
            worker.join()


def test_PRCQ_46(bench, git_http, tmp_path):
    """Keep the submodule checkout empty when submodule downloads are off."""
    child = Repository(git_http, tmp_path / "child")
    child.publish({"marker": "child\n"})
    repo = _build_repo(bench, git_http, tmp_path,
                       "COPY . /source\nRUN test ! -e /source/vendor/fixture/marker && echo disabled > /artifact\n")
    git("-C", repo.checkout, "submodule", "add", child.url, "vendor/fixture")
    git("-C", repo.checkout, "commit", "-am", "Add local submodule")
    git("-C", repo.checkout, "update-server-info")
    app = register(bench, repo, is_git_submodules_enabled=False)
    _deploy(bench, app, timeout=55)
    _artifact(bench, app, "disabled")


def test_PRCQ_47(bench, git_http, tmp_path):
    """Download a Git LFS payload from the local fixture when Git LFS is on."""
    payload = b"local-lfs-content\n"
    oid = hashlib.sha256(payload).hexdigest()
    pointer = f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(payload)}\n"
    repo = _build_repo(bench, git_http, tmp_path, "COPY asset /artifact\n", asset=pointer)
    # Commit the pointer before adding attributes so fixture creation needs no clean filter.
    (repo.checkout / ".gitattributes").write_text("asset filter=lfs diff=lfs merge=lfs -text\n", encoding="utf-8")
    git("-C", repo.checkout, "add", ".gitattributes")
    git("-C", repo.checkout, "commit", "-m", "Track fixture asset with LFS")
    with _smart_git(repo, git_http, lfs=payload):
        app = register(bench, repo, is_git_lfs_enabled=True)
        _deploy(bench, app, timeout=55)
        _artifact(bench, app, payload.decode().strip())


def test_PRCQ_48(bench, git_http, tmp_path):
    """Deploy an old pinned commit with shallow cloning enabled."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("old-shallow")})
    pinned = _git_head(repo)
    repo.publish({COMPOSE: _stack_marker("middle")})
    repo.publish({COMPOSE: _stack_marker("tip")})
    with _smart_git(repo, git_http):
        copy = tmp_path / "shallow-control"
        git("clone", "--depth=1", repo.url, copy)
        check(git("-C", copy, "rev-list", "--count", "HEAD") == "1",
              "The direct Git control did not make a shallow checkout")
        app = register(bench, repo, git_commit_sha=pinned, is_git_shallow_clone_enabled=True)
        _deploy(bench, app, timeout=55)
        _live_marker(bench, app, "old-shallow")


def test_PRCQ_49(bench, page, git_http, tmp_path):
    """Keep a commit pin when changing the branch and use the new branch after clearing it."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("pinned")})
    pinned = _git_head(repo)
    branch_tip = _branch(repo, "replacement", "replacement")
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    app = register(bench, repo, git_commit_sha=pinned, project_uuid=project, environment_uuid=environment)
    route = f"applications/{app}"
    bench.api("PATCH", route, 200, {"git_branch": "replacement"})
    check(bench.api("GET", route)["git_commit_sha"] == pinned, "Changing the branch cleared the pin")
    _deploy(bench, app, timeout=35)
    _live_marker(bench, app, "pinned")
    bench.api("PATCH", route, 200, {"git_commit_sha": "HEAD"})
    deployment = _deploy(bench, app, timeout=35)
    _live_marker(bench, app, "replacement")
    row = bench.api("GET", f"deployments/{deployment}")
    check(row.get("commit") == branch_tip, "The deployment API did not report the deployed branch commit")
    message = "Fixture release replacement"
    check((row.get("commit_message") or "").strip() == message,
          "The deployment API did not report the message of the deployed commit")
    visit(bench, page, f"/project/{project}/environment/{environment}/application/{app}/deployment")
    bench.step = "Compare the displayed commit message and SHA with the deployment API"
    message_link = page.get_by_text(message, exact=True).filter(visible=True).first
    message_link.wait_for(timeout=8000)
    commit_cell = message_link.locator("..")
    displayed = re.findall(r"\b[0-9a-f]{7,64}\b", commit_cell.inner_text())
    check(any(sha == branch_tip[:7] or sha == branch_tip for sha in displayed),
          f"Dashboard commit: {', '.join(displayed) or 'missing'}. Expected {branch_tip[:7]} or {branch_tip}")


def test_PRCQ_50(bench, git_http, tmp_path):
    """Use the commit pointed to by an annotated release tag selected as branch."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("released")})
    sha = _git_head(repo)
    git("-C", repo.checkout, "tag", "-a", "v1.2.3", "-m", "Annotated fixture tag")
    tag_object = git("-C", repo.checkout, "rev-parse", "refs/tags/v1.2.3")
    repo.publish({COMPOSE: _stack_marker("tip")})
    app = register(bench, repo, git_branch="v1.2.3")
    deployment = _deploy(bench, app, timeout=45)
    _live_marker(bench, app, "released")
    row = bench.api("GET", f"deployments/{deployment}")
    check(row.get("commit") == sha,
          f"API commit: {_commit_display(row.get('commit'))}. Expected peeled commit: {sha}. Tag object: {tag_object}")


def test_PRCQ_51(bench, git_http, tmp_path):
    """Deploy a branch that contains a slash and dot."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("main")})
    branch = "release/topic-7.1"
    expected = _branch(repo, branch, "unusual-ref")
    check(git("ls-remote", repo.url, f"refs/heads/{branch}").partition("\t")[0] == expected,
          "The local fixture did not advertise the branch")
    app = register(bench, repo, git_branch=branch)
    check(bench.api("GET", f"applications/{app}")["git_branch"] == branch,
          "The saved branch name changed")
    _deploy(bench, app, timeout=45)
    _live_marker(bench, app, "unusual-ref")


def test_PRCQ_52(bench):
    """Use the last matching watch pattern across includes and exclusions."""
    patterns = "site/**\n!site/generated/**\nsite/generated/keep.html"
    with _case(bench) as repo:
        route, secret = _application(bench, repo, provider="gitlab", watch_paths=patterns)
        excluded = "site/generated/drop.html"
        included = "site/generated/keep.html"
        first = repo.commit(MAIN, {excluded: "excluded"}, parent=repo.base)
        _gitlab_push(bench, repo, secret, repo.base, first, [_commit(first, "Excluded", added=[excluded])], 1)
        second = repo.commit(MAIN, {included: "included"}, parent=first)
        _gitlab_push(bench, repo, secret, first, second, [_commit(second, "Included", added=[included])], 1)
        _queued(bench, route, second)
        check(not any(row.get("commit") == first and row["status"] != "skipped"
                      for row in _history(bench, route)), "The excluded path queued a deployment")


def test_PRCQ_54(bench, git_http, tmp_path):
    """Use a Git Compose build argument and keep its file secret out of the running service."""
    compose = "services:\n" + web("""    build:
      context: .
      args:
        PRCQ_LABEL: fixture-label
      secrets:
        - build-input
""", image=False) + "secrets:\n  build-input:\n    file: ./build-input.txt\n"
    repo = _publish(bench, git_http, tmp_path, {
        COMPOSE: compose,
        "build-input.txt": "fixture-secret\n",
        "Dockerfile": f"""FROM {IMAGE}
ARG PRCQ_LABEL
RUN --mount=type=secret,id=build-input,required=true test "$(cat /run/secrets/build-input)" = fixture-secret && printf '%s' "$PRCQ_LABEL" >/artifact
""",
    })
    _docker_reference(bench, repo, 'test "$(cat /artifact)" = fixture-label && '
                      'test ! -e /run/secrets/build-input', build=True)
    app = register(bench, repo, use_build_secrets=False)
    _outcome(bench, queue(bench, app), "Build with the Compose argument and file secret", 55)
    bench.step = "Check the built artifact and the absence of the runtime secret mount"
    result = run_in(part(bench, app), "sh", "-c", """
if ! test -f /artifact; then echo 'Build artifact: missing.'
elif test "$(cat /artifact)" = fixture-label; then echo 'Build artifact: correct.'
else echo 'Build artifact: incorrect.'; fi
if test -e /run/secrets/build-input; then echo 'Runtime secret mount: present.'
else echo 'Runtime secret mount: absent.'; fi
""")
    expected = "Build artifact: correct.\nRuntime secret mount: absent."
    check(result == expected, result if re.fullmatch(
        r"Build artifact: (?:missing|correct|incorrect)\.\nRuntime secret mount: (?:present|absent)\.",
        result) else "Unexpected fixture output")


def test_PRCQ_55(bench, git_http, tmp_path):
    """Preserve a tracked symlink and executable script while honoring the Git build ignore list."""
    repo = _build_repo(bench, git_http, tmp_path, """COPY . /source
RUN test ! -e /source/discard.txt && test -L /source/read-marker && /source/read-marker >/artifact
""", **{".dockerignore": "*\n!read-marker\n!script.sh\n", "discard.txt": "ignored",
        "script.sh": "#!/bin/sh\nprintf '%s\\n' executable-link\n"})
    (repo.checkout / "script.sh").chmod(0o755)
    (repo.checkout / "read-marker").symlink_to("script.sh")
    git("-C", repo.checkout, "add", "script.sh", "read-marker")
    git("-C", repo.checkout, "commit", "-m", "Track executable script and symlink")
    git("-C", repo.checkout, "update-server-info")
    _docker_reference(bench, repo, 'test "$(cat /artifact)" = executable-link', build=True)
    app = register(bench, repo)
    _deploy(bench, app, timeout=55)
    _artifact(bench, app, "executable-link")


def test_PRCQ_56(bench, git_http, tmp_path):
    """Reject a missing Git branch instead of deploying the default branch."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("default")})
    app = register(bench, repo, git_branch="missing-branch", instant_deploy=False)
    check(bench.api("GET", f"applications/{app}")["git_branch"] == "missing-branch",
          "The configured branch changed to another branch")
    _deploy(bench, app, expected="failed", timeout=38)
    check(not _parts(app, "web"), "A service from the default branch started")


def test_PRCQ_57(bench, git_http, tmp_path):
    """Roll back to the previous Dockerfile image after changing the Git branch."""
    first_file = (f'FROM {IMAGE}\nRUN echo first >/artifact\nEXPOSE 8080\n'
                  'CMD ["python", "-m", "http.server", "8080"]\n')
    repo = _publish(bench, git_http, tmp_path, {"Dockerfile": first_file})
    first = _git_head(repo)
    host(bench)
    route = from_repo(bench, repo.url, "dockerfile", 8080)
    app = route.split("/")[1]
    _outcome(bench, queue(bench, app), "Deploy the original branch image", 55)
    original = _live_application(bench, app)
    git("-C", repo.checkout, "checkout", "-b", "replacement")
    (repo.checkout / "Dockerfile").write_text(first_file.replace("echo first", "echo second"), encoding="utf-8")
    git("-C", repo.checkout, "commit", "-am", "Build the replacement image")
    git("-C", repo.checkout, "update-server-info")
    tip = _git_head(repo)
    bench.api("PATCH", route, 200, {"git_branch": "replacement"})
    _outcome(bench, queue(bench, app), "Deploy the replacement branch image", 50)
    check(run_in(_live_application(bench, app), "cat", "/artifact") == "second",
          "The replacement branch did not produce the second image")
    rollback = bench.api("POST", route + "/rollback", 200, {"commit": first})["deployment_uuid"]
    row = _outcome(bench, rollback, "Roll back to the original image", 38)
    check(row.get("commit") == first,
          f"Rollback commit: {_commit_display(row.get('commit'))}. Expected: {first}")
    current = _live_application(bench, app)
    check(current["Image"] == original["Image"] and run_in(current, "cat", "/artifact") == "first",
          "The rollback did not restore the earlier image")
    check(bench.api("GET", route)["git_branch"] == "replacement" and first != tip,
          "The rollback changed the configured branch")


def _tag_snapshot(bench, page, url, app, deployment, row):
    container = _live_application(bench, app)
    image = _commit_display(container["Config"]["Image"].rpartition(":")[2])
    artifact = run_in(container, "cat", "/artifact")
    check(artifact in ("first", "second"), "The running image did not contain a fixture revision")
    visit(bench, page, url + "/deployment")
    link = page.locator(f'a[href$="/deployment/{deployment}"]')
    cards = page.locator(".data-table-row").filter(has=link)
    card = cards.first.inner_text(timeout=8000)
    shown = re.findall(r"\b(?:HEAD|[0-9a-f]{7,40})\b", card)
    api = _commit_display(row.get("commit"))
    display = ", ".join(dict.fromkeys(shown)) or "missing"
    return api, display, image, artifact, _skipped_build(row), container["Image"]


def _skipped_build(row):
    logs = json.dumps(row.get("logs") or "").lower()
    return "build step skipped" in logs or "no build needed" in logs


def _release_dockerfile(revision):
    return (f'FROM {IMAGE}\nRUN echo {revision} >/artifact\nEXPOSE 8080\n'
            'CMD ["python", "-m", "http.server", "8080"]\n')


def _snapshot_text(values):
    api, display, image, artifact, skipped, _ = values
    return f"API {api}, page {display}, image tag {image}, code {artifact}, skip log {skipped}"


def test_PRCQ_58(bench, page, git_http, tmp_path):
    """Track annotated and lightweight tag images through a moved tag and rollback."""
    dockerfile = _release_dockerfile("first")
    repo = _publish(bench, git_http, tmp_path, {"Dockerfile": dockerfile})
    first = _git_head(repo)
    tags = ("annotated-fixture", "lightweight-fixture")
    git("-C", repo.checkout, "tag", "-a", tags[0], "-m", "Annotated release")
    git("-C", repo.checkout, "tag", tags[1])
    git("-C", repo.checkout, "update-server-info")
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    apps = {
        tag: register(bench, repo, project_uuid=project, environment_uuid=environment,
                      git_branch=tag, build_pack="dockerfile", ports_exposes="8080",
                      health_check_enabled=False)
        for tag in tags
    }
    urls = {tag: f"/project/{project}/environment/{environment}/application/{app}"
            for tag, app in apps.items()}
    initial_jobs = {tag: queue(bench, app) for tag, app in apps.items()}
    initial = {}
    for tag, app in apps.items():
        deployment = initial_jobs[tag]
        row = _outcome(bench, deployment, f"Deploy {tag} at its first commit", 42)
        initial[tag] = _tag_snapshot(bench, page, urls[tag], app, deployment, row)

    repo.publish({"Dockerfile": dockerfile.replace("echo first", "echo second")})
    second = _git_head(repo)
    git("-C", repo.checkout, "tag", "-fa", tags[0], "-m", "Updated annotated release")
    git("-C", repo.checkout, "tag", "-f", tags[1])
    git("-C", repo.checkout, "update-server-info")
    next_jobs = {tag: queue(bench, app) for tag, app in apps.items()}
    moved = {}
    for tag, app in apps.items():
        deployment = next_jobs[tag]
        row = _outcome(bench, deployment, f"Deploy {tag} after moving it", 42)
        moved[tag] = _tag_snapshot(bench, page, urls[tag], app, deployment, row)

    findings = []
    correct = True
    for tag, app in apps.items():
        route = f"applications/{app}/rollback"
        response = bench.http.post(route, json={"commit": first})
        rollback_info = f"original SHA HTTP {response.status_code}"
        if response.status_code in (400, 404, 422) and initial[tag][0] == "HEAD":
            response = bench.http.post(route, json={"commit": "HEAD"})
            rollback_info += f", recorded HEAD HTTP {response.status_code}"
        restored = False
        if response.status_code == 200:
            deployment = response.json().get("deployment_uuid")
            if deployment:
                try:
                    row = _terminal(bench, deployment, timeout=36)
                except CheckFailed:
                    row = bench.api("GET", f"deployments/{deployment}")
                    rollback_info += ", observation timed out"
                rollback_info += f", deployment {row['status']}"
                if row["status"] == "finished":
                    after = _tag_snapshot(bench, page, urls[tag], app, deployment, row)
                    restored = after[3] == "first" and after[5] == initial[tag][5]
                    rollback_info += f", {_snapshot_text(after)}"
        correct &= (
            initial[tag][:4] in ((first, first[:7], first, "first"), (first, first, first, "first"))
            and moved[tag][:4] in ((second, second[:7], second, "second"), (second, second, second, "second"))
            and restored
        )
        findings.append(
            f"{tag}: initial [{_snapshot_text(initial[tag])}]; moved [{_snapshot_text(moved[tag])}]; "
            f"same image after moving: {initial[tag][5] == moved[tag][5]}; "
            f"rollback [{rollback_info}], restored first image: {restored}"
        )
    bench.step = "Compare tag deployment metadata, moved-tag images and rollback"
    check(correct, f"Expected commits {first} then {second}. " + " | ".join(findings))


def _tag_switch_result(bench, app, capsys, case, label, *, force=False):
    deployment = _force(bench, app) if force else queue(bench, app)
    row = _outcome(bench, deployment, label, 42)
    container = _live_application(bench, app)
    code = run_in(container, "cat", "/artifact")
    check(code in ("first", "second"), "The running image did not contain a fixture revision")
    tag = _commit_display(container["Config"]["Image"].rpartition(":")[2])
    log = f"{label}: code {code}, image tag {tag}, skip log {_skipped_build(row)}"
    with capsys.disabled():
        print(f"{case} {log}", flush=True)
    return code, log


def test_PRCQ_59(bench, git_http, tmp_path, capsys):
    """Deploy a new release tag after editing the branch, then try a force rebuild."""
    repo = _publish(bench, git_http, tmp_path, {"Dockerfile": _release_dockerfile("first")})
    git("-C", repo.checkout, "tag", "-a", "v1.0.0", "-m", "First release")
    git("-C", repo.checkout, "update-server-info")
    app = register(bench, repo, git_branch="v1.0.0", build_pack="dockerfile",
                   ports_exposes="8080", health_check_enabled=False)
    first, initial = _tag_switch_result(bench, app, capsys, "PRCQ-59", "Deploy v1.0.0")
    repo.publish({"Dockerfile": _release_dockerfile("second")})
    git("-C", repo.checkout, "tag", "-a", "v1.1.0", "-m", "Second release")
    git("-C", repo.checkout, "update-server-info")
    bench.api("PATCH", f"applications/{app}", 200, {"git_branch": "v1.1.0"})
    second, normal = _tag_switch_result(bench, app, capsys, "PRCQ-59", "Deploy v1.1.0 normally")
    forced, rebuild = _tag_switch_result(bench, app, capsys, "PRCQ-59", "Force rebuild v1.1.0", force=True)
    check((first, second, forced) == ("first", "second", "second"),
          " | ".join((initial, normal, rebuild)))


def test_PRCQ_60(bench, git_http, tmp_path, capsys):
    """Deploy main, switch to a newer release tag and then return to main."""
    repo = _publish(bench, git_http, tmp_path, {"Dockerfile": _release_dockerfile("first")})
    app = register(bench, repo, build_pack="dockerfile", ports_exposes="8080", health_check_enabled=False)
    first, initial = _tag_switch_result(bench, app, capsys, "PRCQ-60", "Deploy main")
    git("-C", repo.checkout, "checkout", "-b", "release-fixture")
    (repo.checkout / "Dockerfile").write_text(_release_dockerfile("second"), encoding="utf-8")
    git("-C", repo.checkout, "commit", "-am", "Build the second release")
    git("-C", repo.checkout, "tag", "v1.1.0")
    git("-C", repo.checkout, "update-server-info")
    route = f"applications/{app}"
    bench.api("PATCH", route, 200, {"git_branch": "v1.1.0"})
    second, tagged = _tag_switch_result(bench, app, capsys, "PRCQ-60", "Switch from main to v1.1.0")
    bench.api("PATCH", route, 200, {"git_branch": "main"})
    restored, main = _tag_switch_result(bench, app, capsys, "PRCQ-60", "Switch back to main")
    check((first, second, restored) == ("first", "second", "first"),
          " | ".join((initial, tagged, main)))
