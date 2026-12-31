"""Create resources in the dashboard forms and read what was saved through the API."""
import re
import secrets

from playwright.sync_api import TimeoutError as BrowserTimeout

from ..bench import CheckFailed, check, name, wait
from ..running import host
from .test_page_forms import field, settle, shown, visit

# Selector sources: PHP is tag v4.8.0-rc.2 under resources/views/livewire/project,
# Go is origin/laravel-go under resources/js/inertia. Each helper call below names both.


def _environment(bench):
    server = host(bench)
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    return server, project, env


def _new(bench, page, kind):
    server, project, env = _environment(bench)
    destination = bench.api("GET", f"servers/{server}/destinations")[0]["uuid"]
    visit(bench, page, f"/project/{project}/environment/{env}/new?type={kind}&destination={destination}")


def _press(page, label):
    button = page.get_by_role("button", name=label, exact=True).filter(visible=True)
    shown(button, f"the button {label}").click()
    settle(page)


def _created(bench, page):
    bench.step = "Wait for the new application"
    try:
        page.wait_for_url(re.compile(r"/application/[^/?#]+"), timeout=60_000)
    except BrowserTimeout:
        raise CheckFailed("The form did not create an application") from None
    return bench.api("GET", "applications/" + re.search(r"/application/([^/?#]+)", page.url)[1])


def _dockerfile(bench, page, content):
    _new(bench, page, "dockerfile")
    bench.step = "Enter the Dockerfile"
    # PHP new/simple-dockerfile.blade.php:12, Go components/resource-create/SimpleDockerfile.svelte:40 (Monaco)
    shown(page.locator(".monaco-editor .view-lines"), "the Dockerfile editor").click()
    page.keyboard.press("ControlOrMeta+a")
    page.keyboard.press("Delete")
    page.keyboard.insert_text(content)
    # PHP new/simple-dockerfile.blade.php:9, Go components/resource-create/SimpleDockerfile.svelte:37
    _press(page, "Create application")
    return _created(bench, page)


def _repository(bench, page, url):
    _new(bench, page, "public")
    bench.step = "Check the repository address"
    # PHP new/public-git-repository.blade.php:14 and :27, Go components/resource-create/PublicRepository.svelte:123 and :137
    field(page, "Repository URL").fill(url)
    _press(page, "Check repository")
    bench.step = "Create the application from the repository"
    # PHP new/partials/build-submit-button.blade.php:11, Go components/resource-create/BuildSubmitButton.svelte:19
    _press(page, "Continue")
    return _created(bench, page)


def test_PRPN_01(bench, page):
    """Use the port of a lowercase expose instruction in a pasted Dockerfile."""
    app = _dockerfile(bench, page, "FROM nginx:1.29.4-alpine\nexpose 8080\n")
    check(str(app["ports_exposes"]) == "8080", "The form did not save the exposed port")


def test_PRPN_02(bench, page):
    """Use the port of the final stage of a pasted multi-stage Dockerfile."""
    app = _dockerfile(bench, page, "FROM nginx:1.29.4-alpine AS build\nEXPOSE 3000\n"
                                   "FROM nginx:1.29.4-alpine\nEXPOSE 8080\n")
    check(str(app["ports_exposes"]) == "8080", "The form saved the port of an earlier build stage")


def test_PRPN_03(bench, page):
    """Keep a usable repository address when the pasted address ends with a slash."""
    app = _repository(bench, page, "https://probe.invalid/bench/repository/")
    check(not app["git_repository"].endswith("/.git"), "The saved repository address ends with a slash and .git")


def test_PRPN_04(bench, page):
    """Read the branch from a repository address with a tree path on another Git host."""
    app = _repository(bench, page, "https://probe.invalid/bench/repository/tree/dev")
    check(app["git_branch"] == "dev", "The form saved another branch name")
    check("/tree/" not in app["git_repository"], "The saved repository address still has the branch path")


def test_PRPN_05(bench, page):
    """Accept a pasted image reference that has both a tag and a digest."""
    _new(bench, page, "docker-image")
    digest = secrets.token_hex(32)
    bench.step = "Paste the complete image reference"
    # PHP new/docker-image.blade.php:13 and :10, Go components/resource-create/DockerImage.svelte:53 and :50
    field(page, "Image name").fill("nginx:1.29.4-alpine@sha256:" + digest)
    _press(page, "Create application")
    app = _created(bench, page)
    check(app["docker_registry_image_tag"].endswith(digest), "The digest was not saved")


def test_PRPN_06(bench, page):
    """Copy the environment variables when an environment is cloned in the dashboard."""
    _, project, env = _environment(bench)
    bench.step = "Save an environment variable"
    bench.api("POST", f"projects/{project}/environments/{env}/envs", 201, {"key": "BENCH_SHARED", "value": "0"})
    visit(bench, page, f"/project/{project}/environment/{env}/clone")
    title = name()
    bench.step = "Fill the clone form"
    # PHP clone-me.blade.php:21 and :52, Go pages/Project/Clone.svelte:71 and :96
    field(page, "New name").fill(title)
    row = page.locator("button").filter(has_text="localhost").filter(has_text="coolify")
    shown(row, "the destination row").click()
    settle(page)
    # PHP clone-me.blade.php:167, Go pages/Project/Clone.svelte:31
    _press(page, "Clone to environment")

    def cloned():
        rows = bench.api("GET", f"projects/{project}/environments")
        return next((item["uuid"] for item in rows if item["name"] == title), None)

    bench.step = "Read the variables of the new environment"
    copy = wait(cloned, "the cloned environment", 60)
    keys = [item["key"] for item in bench.api("GET", f"projects/{project}/environments/{copy}/envs")]
    check("BENCH_SHARED" in keys, "The cloned environment has no copy of the variable")
