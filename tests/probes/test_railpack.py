"""Source build probe report for v4.8.0-rc.2.

Source references marked Job are in ApplicationDeploymentJob.php. Predictions
refer to PHP. Build settings and flags are documented in the application API
and in the General and Environment Variables forms.

| PRRP | Behavior | Source to inspect | Promise | Expected |
| --- | --- | --- | --- | --- |
| 01 | Literal Railpack build input | Job:3386, 5450 | Literal build value and build-only scope | Fail: trim can remove data quotes |
| 02 | Changed build variable at the same commit | Job:2370, 5571 | Build variable edits require a fresh build result | Unsure: skip decision and secret cache key must agree |
| 03 | Static Railpack publish directory | Job:5875–5885 | Serve the selected build output | Unsure: publish path assumes the artifact is under /app |
| 04 | Changed source with cache and exact commit | Job:1762–1783, 4978 | Deploy branch head and record the built commit | Unsure: checkout, image lookup and deployment metadata must agree |
| 05 | Failed build retains the release and skips the post hook | Job:1789, 815 | Pre hook runs on old container; post runs on completed deployment | Unsure |
| 06 | Install, build and start overrides | Job:5488, 5758–5763 | All three command settings apply | Unsure: install follows a separate path from build and start |
| 07 | Python monorepo and first port | Job:422, 2967, 5774 | Base directory and generated default PORT | Unsure: planning and build entry points must agree on directory |
| 08 | Go standard-library build | Job:5758–5763 | Build and start overrides apply to detected provider | Pass |
| 09 | Nixpacks PHP start command | Job:5338–5350 | Nixpacks applies the configured start command | Unsure: PHP defaults may override start |
| 10 | Docker build labels and runtime limit | Job:5591, DockerBuildOptions.php:30 | Build placeholder, quoted label and runtime options | Unsure: frontend must apply buildx image metadata |
| 11 | Change build pack without changing the commit | Job:2370, ApplicationsController.php:4090 | Saved build pack applies on deploy | Unsure: the same commit also names the cached image |

Runner triage: seven passed and four failed on all three profiles. The revised
probes have only been checked statically.

PRRP-01, real PHP bug. Set a Railpack build-only literal input to 'demo'
(including both quotes), write it to a file during the build, and serve the
file. Expected: both quotes. Observed: served bytes differed on all profiles.
PHP is expected to serve demo without quotes. Job:3386 trims every outer
single quote before exporting the build environment. Job:5450 does the same
for Railpack plan variables. A maintainer could reject the exact byte diagnosis
if the rerun reports a different payload mismatch. It is not yet confirmed on Go.

PRRP-03, test fault. The probe now selects nginx:alpine, the only value in
StaticImageTypes.php:7. The rejected version never reached the static build.

PRRP-06, likely fixture fault, not confirmed. Set install to node install.cjs,
build to node compile.cjs, and start to node launch.cjs. The install script
writes install-proof.txt, which the build script reads. Expected: the app
serves install/build/start. Observed: deployment did not finish successfully.
Job:5488 and Job:5813–5818 delegate install to Railpack. The release source
does not establish that a root source script is available in its install
layer or that the build inherits arbitrary install output. A maintainer
could reject the fixture for that dependency. The refined messages distinguish
missing script, missing output and other stages when logs identify them.

PRRP-10, likely Railpack integration bug. Build a Node app with
--label com.example.revision={{SOURCE_COMMIT}} and inspect the image label.
Expected: the checked-out commit. Observed: the running container's label
was absent or different. Job:6664–6668 expands the placeholder. Job:5591–5595
passes the flag to Buildx with the Railpack frontend, which may discard
image labels. A maintainer could reject that cause if the image label is
correct and the discrepancy only exists on the container, or if only the
placeholder substitution fails. The probe now checks those separately.

No security findings.
"""

import ipaddress
import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import DOCKERFILE, containers, queue
from ..running import host, inspect


BASE = "python:3.12.11-alpine3.22"

NODE_SERVER = """const fs = require('node:fs');
const http = require('node:http');
http.createServer((req, res) => {
  res.end(fs.readFileSync('release.txt', 'utf8'));
}).listen(Number(process.env.PORT || 8080), '0.0.0.0');
"""

PYTHON_SERVER = """import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(Path("release.txt").read_bytes())

HTTPServer(("0.0.0.0", int(os.environ.get("PORT", "8080"))), Handler).serve_forever()
"""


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


def publish(bench, checkout, files):
    bench.step = "Commit and publish the Git fixture files"
    for relative, content in files.items():
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git("-C", checkout, "add", "--", ".")
    git("-C", checkout, "commit", "-m", "Update build fixture")
    git("-C", checkout, "update-server-info")
    return git("-C", checkout, "rev-parse", "HEAD")


def verify_tip(bench, url, tip):
    bench.step = "Check that the Git HTTP server advertises the new commit"
    advertised = git("ls-remote", url, "refs/heads/main")
    check(advertised.partition("\t")[0] == tip, "The Git fixture advertised the wrong commit")


@contextmanager
def repository(bench, files):
    """Serve a changing repository using the Docker host's Git HTTP fixture."""
    host(bench)
    with tempfile.TemporaryDirectory() as temporary:
        served, checkout = Path(temporary) / "served", Path(temporary) / "checkout"
        served.mkdir()
        server, repo = name(), name() + ".git"
        bench.step = "Initialize the Git fixture"
        git("init", "--initial-branch=main", f"--separate-git-dir={served / repo}", checkout)
        tip = publish(bench, checkout, files)
        bench.step = "Start the Git HTTP fixture"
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
            verify_tip(bench, url, tip)
            yield url, checkout, tip
        finally:
            bench.step = "Remove the Git HTTP fixture"
            docker_checked("Could not remove the Git HTTP fixture", "rm", "-f", server)


def save(bench, route, **fields):
    bench.step = "Save the build settings"
    bench.api("PATCH", route, 200, fields)


def application(bench, url, pack="railpack", port=8080, **fields):
    project = bench.project()
    bench.step = "Find the fixture environment"
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Create the source application"
    args = dict(project_uuid=project, environment_uuid=env, server_uuid=bench.server,
                name=name(), git_repository=url, git_branch="main", build_pack=pack,
                ports_exposes=str(port), autogenerate_domain=False, is_git_shallow_clone_enabled=False)
    app = bench.api("POST", "applications/public", 201, args | fields)["uuid"]
    route = "applications/" + app
    save(bench, route, health_check_enabled=True, health_check_host="127.0.0.1",
         health_check_port=port, health_check_path="/", health_check_interval=1,
         health_check_timeout=3, health_check_retries=30, health_check_start_period=0)
    return route


def variable(bench, route, key, value, *, method="POST", **flags):
    bench.step = "Save a fixture environment variable"
    bench.api(method, route + "/envs", 201,
              dict(key=key, value=value, is_buildtime=True, is_runtime=False) | flags)


def deploy(bench, route, *, outcome="finished", previous=None, failure=None):
    app = route.split("/")[1]
    uuid = queue(bench, app)
    bench.step = "Wait for the source deployment result"

    def ended():
        row = bench.api("GET", "deployments/" + uuid)
        state = row["status"]
        if state in ("queued", "in_progress"):
            return None
        if state != outcome:
            check(False, failure(row) if failure else "The deployment reached a different terminal state")
        return row

    row = wait(ended, "the expected deployment state", 90)
    bench.step = "Find the running application container"

    def live():
        ids = containers(app)
        if len(ids) != 1:
            return None
        current = inspect(ids[0])
        if current and current["State"]["Running"] and current["Id"] != previous:
            return current
        return None

    return wait(live, "one running container for the release", 45), row


def reply(bench, container, expected, *, port=8080, path="/", status=200):
    bench.step = "Read the HTTP response from the deployed source"
    address = ipaddress.IPv4Address(container["NetworkSettings"]["Networks"]["coolify"]["IPAddress"])

    def read():
        try:
            return httpx.get(f"http://{address}:{port}{path}", timeout=3, trust_env=False)
        except httpx.TransportError:
            return None

    response = wait(read, "the container HTTP listener", 30)
    check(response.status_code == status, f"Expected HTTP {status}, got {response.status_code}")
    if expected is not None:
        check(response.text == expected, "The container served the wrong build output")
    return response.text


def node_files(*, build=None, body="node-source"):
    package = {"name": "source-build-fixture", "version": "1.0.0",
               "scripts": {"start": "node serve.cjs"}, "engines": {"node": "22"}}
    if build is not None:
        package["scripts"]["build"] = "node build.cjs"
    lock = {"name": package["name"], "version": package["version"], "lockfileVersion": 3,
            "requires": True, "packages": {"": {"name": package["name"], "version": package["version"],
                                               "engines": package["engines"]}}}
    files = {"package.json": json.dumps(package), "package-lock.json": json.dumps(lock),
             "serve.cjs": NODE_SERVER, "release.txt": body}
    if build is not None:
        files["build.cjs"] = build
    return files


def build_value_script(key):
    return f"""const fs = require('node:fs');
if (!Object.hasOwn(process.env, '{key}')) process.exit(1);
fs.writeFileSync('release.txt', process.env.{key});
"""


def test_PRRP_01(bench):
    """Keep punctuation and literal dollar references in a Railpack build secret."""
    value = "'  café # = $OTHER ${OTHER} \\path \"quoted\"  '"
    with repository(bench, node_files(build=build_value_script("PRRP_INPUT"))) as (url, _, _):
        route = application(bench, url, use_build_secrets=True)
        variable(bench, route, "PRRP_INPUT", value, is_literal=True)
        container, _ = deploy(bench, route)
        actual = reply(bench, container, None)
        bench.step = "Compare the bytes of the literal build input"
        check(actual != value[1:-1], "The literal build input lost both outer single quotes")
        check(actual.startswith("'"), "The literal build input lost its opening single quote")
        check(actual.endswith("'"), "The literal build input lost its closing single quote")
        check("$OTHER" in actual and "${OTHER}" in actual, "The literal build input changed its dollar references")
        check(actual == value, "The literal build input changed characters between the single quotes")
        bench.step = "Check that the build-only input is absent at runtime"
        check(not any(item.startswith("PRRP_INPUT=") for item in container["Config"]["Env"]),
              "A build-only variable reached the running container")


def test_PRRP_02(bench):
    """Rebuild the same Railpack commit when a build-only variable changes."""
    with repository(bench, node_files(build=build_value_script("PRRP_VERSION"))) as (url, _, tip):
        route = application(bench, url, disable_build_cache=False)
        variable(bench, route, "PRRP_VERSION", "build-one")
        first, first_job = deploy(bench, route)
        reply(bench, first, "build-one")
        variable(bench, route, "PRRP_VERSION", "build-two", method="PATCH")
        second, second_job = deploy(bench, route, previous=first["Id"])
        reply(bench, second, "build-two")
        bench.step = "Check that both builds used the same source revision"
        check(first_job.get("commit") == second_job.get("commit") == tip,
              "The variable change did not keep the same source commit")
        check(second["Image"] != first["Image"], "The changed build input reused the first image")


def test_PRRP_03(bench):
    """Serve the Railpack static artifact from the selected publish directory."""
    files = node_files(build="""const fs = require('node:fs');
fs.mkdirSync('out/site', {recursive: true});
fs.writeFileSync('out/site/index.html', 'built-static-index');
fs.writeFileSync('out/site/asset.txt', 'built-static-asset');
""")
    files["index.html"] = "wrong-root-index"
    with repository(bench, files) as (url, _, _):
        route = application(bench, url, port=80, is_static=True,
                            build_command="node build.cjs", publish_directory="/out/site/", static_image="nginx:alpine")
        container, _ = deploy(bench, route)
        reply(bench, container, "built-static-index", port=80)
        reply(bench, container, "built-static-asset", port=80, path="/asset.txt")
        reply(bench, container, None, port=80, path="/release.txt", status=404)


def test_PRRP_04(bench):
    """Deploy a changed source file with cache enabled and report its commit."""
    with repository(bench, node_files(build="""const fs = require('node:fs');
fs.copyFileSync('version.txt', 'release.txt');
""") | {"version.txt": "first-source"}) as (url, checkout, tip):
        route = application(bench, url, disable_build_cache=False)
        first, initial_job = deploy(bench, route)
        reply(bench, first, "first-source")
        updated_tip = publish(bench, checkout, {"version.txt": "second-source"})
        verify_tip(bench, url, updated_tip)
        second, updated_job = deploy(bench, route, previous=first["Id"])
        reply(bench, second, "second-source")
        bench.step = "Compare deployment commits with the served Git revisions"
        check(initial_job.get("commit") == tip, "The first deployment reported the wrong commit")
        check(updated_job.get("commit") == updated_tip, "The second deployment reported the wrong commit")


def test_PRRP_05(bench):
    """Keep the live release and skip the post-deployment hook after a source build fails."""
    with repository(bench, node_files(body="still-serving")) as (url, _, _):
        route = application(bench, url, post_deployment_command="touch /tmp/prrp-first-post")
        first, _ = deploy(bench, route)
        bench.step = "Wait for the successful deployment's post hook"

        def hook(path):
            try:
                return docker("exec", first["Id"], "test", "-f", path) == ""
            except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                return False

        wait(lambda: hook("/tmp/prrp-first-post"), "the first post-deployment hook", 35)
        save(bench, route, build_command="node missing-build-file.cjs",
             pre_deployment_command="touch /tmp/prrp-pre",
             post_deployment_command="touch /tmp/prrp-second-post")
        kept, _ = deploy(bench, route, outcome="failed")
        bench.step = "Check the live container and deployment hooks after the failure"
        check(kept["Id"] == first["Id"], "The failed build replaced the old container")
        check(hook("/tmp/prrp-pre"), "The pre-deployment hook did not run on the old container")
        hook_state = docker_checked("Could not inspect the failed release hook path", "exec", kept["Id"],
                                    "sh", "-c", "if test -e /tmp/prrp-second-post; then printf present; fi")
        check(hook_state == "", "The failed deployment ran its post-deployment hook")
        reply(bench, kept, "still-serving")


def override_failure(row):
    """Classify known fixture failures without including the deployment log."""
    logs = row.get("logs")
    if isinstance(logs, str):
        try:
            logs = json.loads(logs)
        except ValueError:
            pass
    if isinstance(logs, list):
        logs = "\n".join(str(entry.get("output") or entry.get("message") or "")
                         for entry in logs if isinstance(entry, dict))
    logs = logs if isinstance(logs, str) else ""
    if re.search(r"Cannot find module[^\n]*install\.cjs", logs):
        return "The Railpack install override could not find its source script"
    if re.search(r"ENOENT[^\n]*install-proof\.txt", logs):
        return "The Railpack build override could not read the install output"
    if re.search(r"Cannot find module[^\n]*compile\.cjs", logs):
        return "The Railpack build override could not find its source script"
    if re.search(r"Cannot find module[^\n]*(?:launch|unused-start)\.cjs", logs):
        return "The Railpack start step could not find its entry point"
    if "Building docker image with Railpack" in logs:
        return "The Railpack override deployment failed after reaching image build"
    if "Generating Railpack build plan" in logs:
        return "The Railpack override deployment failed before image build"
    return "The Railpack override deployment failed without an identifiable stage"


def test_PRRP_06(bench):
    """Use Railpack install, build and start overrides in the saved order."""
    files = node_files(build="process.exit(1);\n")
    files["package.json"] = files["package.json"].replace("node serve.cjs", "node unused-start.cjs")
    files.update({
        "install.cjs": "require('node:fs').writeFileSync('install-proof.txt', 'install');\n",
        "compile.cjs": """const fs = require('node:fs');
fs.writeFileSync('release.txt', fs.readFileSync('install-proof.txt', 'utf8') + '/build');
""",
        "launch.cjs": "require('node:fs').appendFileSync('release.txt', '/start'); require('./serve.cjs');\n",
    })
    with repository(bench, files) as (url, _, _):
        route = application(bench, url, install_command="node install.cjs",
                            build_command="node compile.cjs", start_command="node launch.cjs")
        container, _ = deploy(bench, route, failure=override_failure)
        actual = reply(bench, container, None)
        bench.step = "Compare the install, build and start output"
        check(actual.startswith("install/"), "The Railpack response is missing the install override output")
        check(actual.startswith("install/build/"), "The Railpack response is missing the build override output")
        check(actual == "install/build/start", "The Railpack response differs from the start override output")


def test_PRRP_07(bench):
    """Build the Python subproject and use the first exposed port as the runtime default."""
    files = {"package.json": '{"name":"unrelated-node-root","version":"1.0.0"}',
             "release.txt": "wrong-root", "apps/web/main.py": PYTHON_SERVER,
             "apps/web/requirements.txt": "", "apps/web/release.txt": "python-subproject"}
    with repository(bench, files) as (url, _, _):
        route = application(bench, url, port=8081, base_directory="/apps/web",
                            ports_exposes="8081,8082", start_command="python main.py")
        container, _ = deploy(bench, route)
        bench.step = "Read the port passed into the Python application"
        check("PORT=8081" in container["Config"]["Env"], "Coolify did not use the first exposed port")
        reply(bench, container, "python-subproject", port=8081)


def test_PRRP_08(bench):
    """Build and run a Go project that needs only the standard library."""
    files = {"go.mod": "module example.invalid/testbench\n\ngo 1.23\n", "main.go": """
package main
import (
    "fmt"
    "net/http"
    "os"
)
func main() {
    port := os.Getenv("PORT")
    if port == "" { port = "8080" }
    http.HandleFunc("/", func(w http.ResponseWriter, _ *http.Request) {
        fmt.Fprint(w, "go-source")
    })
    if err := http.ListenAndServe(":"+port, nil); err != nil { panic(err) }
}
"""}
    with repository(bench, files) as (url, _, _):
        route = application(bench, url, build_command="go build -o web .", start_command="./web")
        container, _ = deploy(bench, route)
        reply(bench, container, "go-source")


def test_PRRP_09(bench):
    """Run a PHP source application with Nixpacks and its saved start command."""
    files = {"composer.json": '{"name":"fixture/source","require":{"php":">=8.2"}}',
             "index.php": "<?php echo 'php-source';\n"}
    with repository(bench, files) as (url, _, _):
        route = application(bench, url, "nixpacks", start_command="php -S 0.0.0.0:8080 index.php")
        container, _ = deploy(bench, route)
        reply(bench, container, "php-source")


def test_PRRP_10(bench):
    """Apply custom build labels and a runtime Docker option to a Railpack release."""
    with repository(bench, node_files()) as (url, _, tip):
        route = application(bench, url)
        save(bench, route,
             custom_docker_build_options='--label "com.example.prrp.revision={{SOURCE_COMMIT}}" --label "com.example.prrp.text=a # b"',
             custom_docker_run_options="--shm-size=96m")
        container, job = deploy(bench, route)
        bench.step = "Check which revision the deployment reports"
        check(job.get("commit") == tip, "The Railpack deployment reported the wrong source commit")
        bench.step = "Read custom build labels from the Railpack image"
        revision_label = "com.example.prrp.revision"
        text_label = "com.example.prrp.text"
        raw = docker_checked("Could not inspect the Railpack image labels", "image", "inspect",
                             "--format", "{{json .Config.Labels}}", container["Image"])
        try:
            image_labels = json.loads(raw) or {}
        except ValueError:
            raise CheckFailed("Docker returned an unreadable Railpack image label map") from None
        check(revision_label in image_labels or text_label in image_labels,
              "The Railpack image is missing both custom build labels")
        check(revision_label in image_labels, "The Railpack image is missing the source commit build label")
        check(image_labels[revision_label] == tip, "The Railpack image source commit label differs from the checked-out commit")
        check(text_label in image_labels, "The Railpack image is missing the quoted text build label")
        check(image_labels[text_label] == "a # b", "The Railpack image changed the quoted build label text")
        bench.step = "Check build labels and shared memory on the running container"
        labels = container["Config"]["Labels"]
        check(labels.get(revision_label) == tip, "The container did not inherit the image source commit label")
        check(labels.get(text_label) == "a # b", "The container did not inherit the image quoted text label")
        check(container["HostConfig"]["ShmSize"] == 96 * 1024 * 1024, "The runtime shared memory limit was not applied")
        reply(bench, container, "node-source")


def test_PRRP_11(bench):
    """Switch one commit from Nixpacks to Railpack and then to Dockerfile."""
    dockerfile = DOCKERFILE.replace("os.environ['TEST_MARKER']", "'dockerfile-source'")
    with repository(bench, node_files() | {"Dockerfile": dockerfile}) as (url, _, tip):
        route = application(bench, url, "nixpacks")
        nixpacks, _ = deploy(bench, route)
        reply(bench, nixpacks, "node-source")

        save(bench, route, build_pack="railpack")
        railpack, railpack_job = deploy(bench, route, previous=nixpacks["Id"])
        reply(bench, railpack, "node-source")
        bench.step = "Check that the Railpack deployment built a fresh image for the same commit"
        check(railpack["Image"] != nixpacks["Image"] and railpack_job.get("commit") == tip,
              "The Railpack switch reused the Nixpacks build or changed the source revision")

        save(bench, route, build_pack="dockerfile")
        dockerfile_container, dockerfile_job = deploy(bench, route, previous=railpack["Id"])
        reply(bench, dockerfile_container, "dockerfile-source")
        bench.step = "Check the final build pack and commit"
        check(bench.api("GET", route).get("build_pack") == "dockerfile", "The final build pack was not saved")
        check(dockerfile_job.get("commit") == tip, "The Dockerfile deployment reported the wrong commit")
