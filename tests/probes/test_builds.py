"""Build probe report.

Predictions refer to the PHP source. Job means ApplicationDeploymentJob.php.
API means ApplicationsController.php.

| PRBD | Behavior | Source to inspect | Promise | Expected |
| --- | --- | --- | --- | --- |
| 01 | Target and inherited health check | Job:552, 5594; shared.php:5434 | API target selection; Docker stage inheritance | Unsure |
| 03 | Ignore EXPOSE text in a heredoc | docker.php:766–773 | Docker heredoc contents are data | Fail: first matching line wins |
| 04 | Global ARG, continued FROM and heredoc | Job:6875–6921, 6971 | Dockerfile grammar and build variable setting | Unsure: injection must follow the full FROM |
| 05 | Disable ARG injection but keep declared values | Job:6957, 6733 | Injection setting and Docker ARG scope | Unsure |
| 06 | BuildKit secrets in exec and heredoc RUN | Job:7116–7126 | Build secrets setting and Docker RUN forms | Unsure: both forms go through text rewriting |
| 07 | Disable application build cache | Job:373, 6230 | API disable_build_cache | Pass |
| 08 | Hooks around a failed build | Job:797, 815, 4097 | UI: pre runs on old container, post on completed deployment | Unsure |
| 09 | Nested Dockerfile and relative build context | Job:409, 1543, 6233 | Base directory and Dockerfile location fields | Unsure: context and file paths are computed separately |
| 10 | Static publish directory and SPA | Job:6259–6272 | API publish directory and SPA settings | Unsure: build artifact copied from /app |
| 11 | Clear custom Nginx routing | API:3763, Job:1946, 6062 | Nullable config and normal static routing | Unsure: cached image may retain the old config |
| 12 | Nixpacks command overrides | Job:4815–4822 | Install, build and start command settings | Unsure: overrides pass through plan generation |

Railpack and other build-server configurations were outside these checks.
Git fixture startup and runtime results are unproven. No security findings.
The runtime tests have not run.
"""

import ipaddress
import json
import os
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import DOCKERFILE, containers, create, encoded, queue
from ..running import host, inspect, running


BASE = "python:3.12.11-alpine3.22"
NGINX = "nginx:1.28.0-alpine"


def save(bench, route, **fields):
    bench.step = "Save the build settings"
    bench.api("PATCH", route, 200, fields)


def health(port):
    return dict(health_check_enabled=True, health_check_host="127.0.0.1",
                health_check_port=port, health_check_path="/", health_check_interval=1,
                health_check_timeout=3, health_check_retries=30, health_check_start_period=0)


def inline(bench, dockerfile, **fields):
    host(bench)
    _, app, _, _ = create(bench, dockerfile=dockerfile)
    route = "applications/" + app
    save(bench, route, **(health(8080) | fields))
    return route


def variable(bench, route, key, value, **fields):
    bench.step = "Save a build variable"
    bench.api("POST", route + "/envs", 201,
              dict(key=key, value=value, is_buildtime=True, is_runtime=False) | fields)


def deploy(bench, route, expected="finished"):
    app = route.split("/")[1]
    uuid = queue(bench, app)
    bench.step = "Wait for the build and deployment to finish"

    def done():
        state = bench.api("GET", "deployments/" + uuid)["status"]
        if state in ("queued", "in_progress"):
            return False
        check(state == expected, "The deployment reached a different terminal state")
        return True

    wait(done, "the expected deployment state", 180)
    bench.step = "Find the running application container"
    ids = wait(lambda: found if len(found := containers(app)) == 1 else None,
               "one running application container", 60)
    return running(bench, ids[0])


def command(container, *args):
    try:
        return docker("exec", container["Id"], *args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def file_text(container, path):
    return command(container, "cat", path)


def require_file(bench, container, path, text):
    bench.step = "Read the expected file from the running container"
    check(file_text(container, path) == text, "The container file is missing or has the wrong content")


def base_healthcheck():
    return "HEALTHCHECK --interval=1s --timeout=2s --retries=30 CMD test -f /tmp/index.html\n"


def test_PRBD_01(bench):
    """Run the selected target with the health check inherited from its parent."""
    dockerfile = DOCKERFILE + "\n" + base_healthcheck() + """
FROM prbd-base AS selected
RUN printf selected >/stage
FROM prbd-base AS unselected
HEALTHCHECK NONE
RUN printf unselected >/stage
"""
    dockerfile = dockerfile.replace(f"FROM {BASE}", f"FROM {BASE} AS prbd-base", 1)
    route = inline(bench, dockerfile, dockerfile_target_build="selected", health_check_enabled=False)
    container = deploy(bench, route)
    require_file(bench, container, "/stage", "selected")
    bench.step = "Read the target's image health check"
    check("test -f /tmp/index.html" in container["Config"].get("Healthcheck", {}).get("Test", []),
          "The target lost its inherited image health check")


def test_PRBD_03(bench):
    """Ignore Dockerfile instruction text inside a heredoc when detecting ports."""
    dockerfile = DOCKERFILE.replace("EXPOSE 8080", """COPY <<'NOTES' /release-notes
EXPOSE 9090
NOTES
EXPOSE 8080""")
    route = inline(bench, dockerfile)
    container = deploy(bench, route)
    require_file(bench, container, "/release-notes", "EXPOSE 9090")
    bench.step = "Check that the actual EXPOSE instruction supplies the port"
    check(str(bench.api("GET", route)["ports_exposes"]) == "8080", "A heredoc line was read as an exposed port")


def test_PRBD_04(bench):
    """Preserve global ARG, continued FROM and RUN, comments and heredoc content."""
    dockerfile = DOCKERFILE.replace(f"FROM {BASE}", """ARG BASE_IMAGE
FROM ${BASE_IMAGE} \\
    AS builder""", 1) + """
# FROM a comment is not a new stage.
RUN printf '%s' \\
    "$PRBD_VALUE" >/continued
RUN <<'SCRIPT'
cat > /script-output <<'TEXT'
from typing import Final
# a comment in the output
TEXT
SCRIPT
"""
    route = inline(bench, dockerfile, use_build_secrets=False)
    variable(bench, route, "BASE_IMAGE", BASE)
    variable(bench, route, "PRBD_VALUE", "a=one # two")
    container = deploy(bench, route)
    require_file(bench, container, "/continued", "a=one # two")
    require_file(bench, container, "/script-output", "from typing import Final\n# a comment in the output")


def test_PRBD_05(bench):
    """Pass declared arguments when automatic injection is disabled."""
    dockerfile = DOCKERFILE + """
ARG PRBD_DECLARED
RUN python -c "import os; open('/build-arguments','w').write(repr((os.getenv('PRBD_DECLARED'), os.getenv('PRBD_UNDECLARED'))))"
"""
    route = inline(bench, dockerfile, inject_build_args_to_dockerfile=False, use_build_secrets=False)
    # The literal flag keeps the reference spellings and spaces.
    value = "  café=# $OTHER ${OTHER}  "
    variable(bench, route, "PRBD_DECLARED", value, is_literal=True)
    variable(bench, route, "PRBD_UNDECLARED", "sent-but-not-declared")
    require_file(bench, deploy(bench, route), "/build-arguments", repr((value, None)))


def test_PRBD_06(bench):
    """Mount a fake build secret in both exec-form and heredoc RUN steps."""
    dockerfile = "# syntax=docker/dockerfile:1.10.0\n" + DOCKERFILE + """
RUN ["python", "-c", "import os; assert os.environ['PRBD_INPUT'] == 'fixture-input'; open('/exec-ok','w').write('ok')"]
RUN <<'SCRIPT'
test "$PRBD_INPUT" = fixture-input
printf ok >/heredoc-ok
SCRIPT
"""
    route = inline(bench, dockerfile, use_build_secrets=True)
    variable(bench, route, "PRBD_INPUT", "fixture-input")
    container = deploy(bench, route)
    require_file(bench, container, "/exec-ok", "ok")
    require_file(bench, container, "/heredoc-ok", "ok")
    bench.step = "Check that the build variable is absent at runtime"
    check(not any(item.startswith("PRBD_INPUT=") for item in container["Config"]["Env"]),
          "The build-only variable is present at runtime")


def test_PRBD_07(bench):
    """Run the same build step again when the application build cache is disabled."""
    build = DOCKERFILE + """
RUN python -c "import uuid; open('/build-id','w').write(uuid.uuid4().hex)"
"""
    route = inline(bench, build, disable_build_cache=False)
    first = deploy(bench, route)
    bench.step = "Read the first build identifier"
    original = file_text(first, "/build-id")
    check(original, "The first build identifier is missing")
    save(bench, route, disable_build_cache=True)
    second = deploy(bench, route)
    bench.step = "Check that the uncached build ran the image step again"
    updated = file_text(second, "/build-id")
    check(updated and updated != original, "The build reused a cached step")


def test_PRBD_08(bench):
    """Run the pre-deployment hook but skip the post-deployment hook when the build fails."""
    route = inline(bench, DOCKERFILE, post_deployment_command="touch /tmp/prbd-initial-post")
    first = deploy(bench, route)
    bench.step = "Wait for the first successful post-deployment hook"
    wait(lambda: command(first, "test", "-f", "/tmp/prbd-initial-post") == "",
         "the successful post-deployment hook", 45)
    save(bench, route, dockerfile=encoded(DOCKERFILE + "\nRUN false\n"),
         pre_deployment_command="touch /tmp/prbd-before",
         post_deployment_command="touch /tmp/prbd-after")
    retained = deploy(bench, route, expected="failed")
    bench.step = "Check the retained container and its two hook paths"
    check(retained["Id"] == first["Id"], "The failed build replaced the previous container")
    check(command(retained, "test", "-f", "/tmp/prbd-before") == "", "The pre-deployment hook did not run")
    check(command(retained, "test", "!", "-e", "/tmp/prbd-after") == "",
          "The post-deployment hook ran after a failed build")


def git(*args):
    try:
        return subprocess.check_output(
            ["git", "-c", "user.name=Testbench", "-c", "user.email=fixture@example.invalid",
             "-c", "core.hooksPath=/dev/null", *map(str, args)],
            env={**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
                 "GIT_TERMINAL_PROMPT": "0"},
            text=True, timeout=30, stderr=subprocess.DEVNULL,
        ).strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The Git fixture command did not complete") from None


def docker_checked(message, *args):
    try:
        return docker(*args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed(message) from None


@contextmanager
def repository(bench, files):
    """Serve a fixture repository over HTTP on the Docker host gateway."""
    host(bench)
    bench.step = "Start the runner Git HTTP fixture"
    with tempfile.TemporaryDirectory() as temporary:
        served, checkout = Path(temporary) / "served", Path(temporary) / "checkout"
        served.mkdir()
        server, repo = name(), name() + ".git"
        git("init", "--initial-branch=main", f"--separate-git-dir={served / repo}", checkout)
        for relative, content in files.items():
            path = checkout / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git("-C", checkout, "add", "--", ".")
        git("-C", checkout, "commit", "-m", "Add build fixture")
        git("-C", checkout, "update-server-info")
        gateway = docker_checked("Could not read the Docker host gateway", "network", "inspect",
                                 "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}")
        check(gateway, "The Docker host gateway is missing")
        docker_checked("Could not start the Git HTTP fixture", "run", "-d", "--rm", "--name", server,
                       "-p", f"{gateway}::8080", "-v", f"{served}:/repos:ro", BASE,
                       "python", "-m", "http.server", "8080", "--directory", "/repos")
        try:
            endpoint = docker_checked("Could not read the Git HTTP fixture port", "port", server, "8080/tcp")
            port = endpoint.partition("\n")[0].rpartition(":")[2]
            check(port.isdecimal(), "Docker did not publish the Git HTTP fixture port")
            origin = f"http://{gateway}:{port}"

            def ready():
                try:
                    return httpx.get(origin + "/", timeout=2, trust_env=False).status_code == 200
                except httpx.TransportError:
                    return False

            wait(ready, "the Git HTTP fixture", 30)
            url = f"{origin}/{repo}"
            tip = git("-C", checkout, "rev-parse", "HEAD")
            advertised = git("ls-remote", url, "refs/heads/main")
            check(advertised.partition("\t")[0] == tip, "The HTTP repository did not advertise the fixture revision")
            yield url
        finally:
            docker_checked("Could not remove the Git HTTP fixture", "rm", "-f", server)


def from_repo(bench, url, pack, port, **fields):
    project = bench.project()
    bench.step = "Find the application environment"
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Create the repository application"
    args = dict(project_uuid=project, environment_uuid=env, server_uuid=bench.server,
                name=name(), git_repository=url, git_branch="main", build_pack=pack,
                ports_exposes=str(port), autogenerate_domain=False,
                # The dumb HTTP fixture cannot serve a shallow clone.
                is_git_shallow_clone_enabled=False)
    app = bench.api("POST", "applications/public", 201, args | fields)["uuid"]
    route = "applications/" + app
    save(bench, route, **health(port))
    return route


def response(bench, container, port, path, body, status=200):
    bench.step = "Read the HTTP response from the deployed image"
    address = ipaddress.IPv4Address(container["NetworkSettings"]["Networks"]["coolify"]["IPAddress"])

    def read():
        try:
            return httpx.get(f"http://{address}:{port}{path}", timeout=3, trust_env=False)
        except httpx.TransportError:
            return None

    reply = wait(read, "an HTTP response from the container", 45)
    check(reply.status_code == status, f"Expected HTTP {status}, got {reply.status_code}")
    if body is not None:
        check(reply.text == body, "The response body differs from the fixture")


def test_PRBD_09(bench):
    """Build the nested Dockerfile using the configured base directory as context."""
    files = {
        "Dockerfile": "FROM scratch\n",
        "content.txt": "repository-root",
        "app/content.txt": "application-base",
        "app/containers/Dockerfile": DOCKERFILE + "\nCOPY content.txt /selected-context\n",
    }
    with repository(bench, files) as url:
        route = from_repo(bench, url, "dockerfile", 8080, base_directory="/app",
                          dockerfile_location="/containers/Dockerfile")
        bench.step = "Save the fixture runtime marker"
        bench.api("POST", route + "/envs", 201,
                  dict(key="TEST_MARKER", value="repo", is_runtime=True, is_buildtime=False))
        require_file(bench, deploy(bench, route), "/selected-context", "application-base")


def test_PRBD_10(bench):
    """Serve only the selected static build directory and fall back to its SPA entry point."""
    files = {"Dockerfile": f"FROM {BASE}\nWORKDIR /app\nCOPY . .\n",
             "index.html": "source-index", "dist/index.html": "published-index",
             "dist/asset.txt": "published-asset", "outside.txt": "outside"}
    with repository(bench, files) as url:
        route = from_repo(bench, url, "dockerfile", 80, is_static=True, is_spa=True,
                          publish_directory="/dist/", static_image=NGINX)
        container = deploy(bench, route)
        response(bench, container, 80, "/", "published-index")
        response(bench, container, 80, "/asset.txt", "published-asset")
        response(bench, container, 80, "/client/settings", "published-index")
        response(bench, container, 80, "/outside.txt", "published-index")


def test_PRBD_11(bench):
    """Apply a custom Nginx route and remove it after the configuration is cleared."""
    with repository(bench, {"index.html": "static-root"}) as url:
        route = from_repo(bench, url, "static", 80, static_image=NGINX)
        config = """server {
    listen 80;
    root /usr/share/nginx/html;
    location = /custom { return 200 custom-response; }
}
"""
        save(bench, route, custom_nginx_configuration=encoded(config))
        first = deploy(bench, route)
        response(bench, first, 80, "/custom", "custom-response")
        save(bench, route, custom_nginx_configuration=None)
        second = deploy(bench, route)
        response(bench, second, 80, "/", "static-root")
        response(bench, second, 80, "/custom", None, status=404)


def test_PRBD_12(bench):
    """Apply Nixpacks install, build and start command overrides in order."""
    files = {
        "package.json": json.dumps({"name": "build-probe", "version": "1.0.0",
                                    "scripts": {"start": "node wrong.cjs"}}),
        "install.cjs": "require('fs').writeFileSync('steps.txt', 'install');\n",
        "build.cjs": "require('fs').appendFileSync('steps.txt', '/build');\n",
        "serve.cjs": """const fs = require('fs');
require('http').createServer((req, res) => {
  res.end(fs.readFileSync('steps.txt', 'utf8') + '/start');
}).listen(8080, '0.0.0.0');
""",
    }
    with repository(bench, files) as url:
        route = from_repo(bench, url, "nixpacks", 8080, install_command="node install.cjs",
                          build_command="node build.cjs", start_command="node serve.cjs")
        response(bench, deploy(bench, route), 8080, "/", "install/build/start")
