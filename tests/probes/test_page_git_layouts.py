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

from ..bench import check
from ..running import host
from .test_builds import from_repo
from .test_compose_git import (
    COMPOSE, IMAGE, Repository, _deploy, _docker_reference, _git_head, _live_application,
    _live_marker, _parts, _publish, _stack_marker, _terminal, git, git_http, part,
    register, run_in, web,
)
from .test_git_webhooks import _case, _gitlab_push, _queued
from .test_page_forms import visit
from .test_previews import MAIN, _application, _commit, _history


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
    page.get_by_text(message, exact=True).filter(visible=True).first.wait_for(timeout=8000)
    sha = re.compile(rf"^{branch_tip[:7]}(?:{branch_tip[7:]}|…|\.\.\.)?$")
    page.get_by_text(sha).filter(visible=True).first.wait_for(timeout=8000)


def test_PRCQ_50(bench, git_http, tmp_path):
    """Use the commit pointed to by an annotated release tag selected as branch."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("released")})
    sha = _git_head(repo)
    git("-C", repo.checkout, "tag", "-a", "v1.2.3", "-m", "Annotated fixture tag")
    repo.publish({COMPOSE: _stack_marker("tip")})
    app = register(bench, repo, git_branch="v1.2.3")
    deployment = _deploy(bench, app, timeout=45)
    _live_marker(bench, app, "released")
    row = bench.api("GET", f"deployments/{deployment}")
    check(row.get("commit") == sha, "The deployment API did not return the commit referenced by the tag")


def test_PRCQ_51(bench, git_http, tmp_path):
    """Deploy a branch that contains a slash, hash sign, and dot."""
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: _stack_marker("main")})
    branch = "release/topic#7.1"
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


def test_PRCQ_53(bench, git_http, tmp_path):
    """Build a nested Compose project with a Dockerfile outside its build context."""
    compose = "services:\n" + web("""    build:
      context: ./context
      dockerfile: ../../containers/Fixture.Dockerfile
""", image=False)
    repo = _publish(bench, git_http, tmp_path, {
        "app/ops/compose.yaml": compose,
        "app/ops/context/marker": "selected-context\n",
        "app/containers/Fixture.Dockerfile": f"FROM {IMAGE}\nCOPY marker /artifact\n",
        "marker": "wrong-context\n",
    })
    app = register(bench, repo, base_directory="/app", docker_compose_location="/ops/compose.yaml")
    _deploy(bench, app, timeout=50)
    _artifact(bench, app, "selected-context")


def test_PRCQ_54(bench, git_http, tmp_path):
    """Pass a Git Compose build argument and file secret only to the build."""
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
    _docker_reference(bench, repo, 'test "$(cat /artifact)" = fixture-label', build=True)
    app = register(bench, repo, use_build_secrets=False)
    _deploy(bench, app, timeout=55)
    _artifact(bench, app, "fixture-label")
    check(run_in(part(bench, app), "sh", "-c",
                 "test ! -e /run/secrets/build-input && test -z \"${PRCQ_LABEL+x}\" && echo absent") == "absent",
          "A build-only value was available at runtime")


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
    first_file = f'FROM {IMAGE}\nRUN echo first >/artifact\nCMD ["sleep", "3600"]\n'
    repo = _publish(bench, git_http, tmp_path, {"Dockerfile": first_file})
    first = _git_head(repo)
    host(bench)
    route = from_repo(bench, repo.url, "dockerfile", 8080, health_check_enabled=False)
    bench.api("PATCH", route, 200, {"health_check_enabled": False})
    app = route.split("/")[1]
    _deploy(bench, app, timeout=32)
    original = _live_application(bench, app)
    git("-C", repo.checkout, "checkout", "-b", "replacement")
    (repo.checkout / "Dockerfile").write_text(first_file.replace("echo first", "echo second"), encoding="utf-8")
    git("-C", repo.checkout, "commit", "-am", "Build the replacement image")
    git("-C", repo.checkout, "update-server-info")
    tip = _git_head(repo)
    bench.api("PATCH", route, 200, {"git_branch": "replacement"})
    _deploy(bench, app, timeout=32)
    check(run_in(_live_application(bench, app), "cat", "/artifact") == "second",
          "The replacement branch did not produce the second image")
    rollback = bench.api("POST", route + "/rollback", 200, {"commit": first})["deployment_uuid"]
    row = _terminal(bench, rollback, 30)
    check(row["status"] == "finished" and row.get("commit") == first,
          "The rollback did not finish with the earlier commit")
    current = _live_application(bench, app)
    check(current["Image"] == original["Image"] and run_in(current, "cat", "/artifact") == "first",
          "The rollback did not restore the earlier image")
    check(bench.api("GET", route)["git_branch"] == "replacement" and first != tip,
          "The rollback changed the configured branch")
