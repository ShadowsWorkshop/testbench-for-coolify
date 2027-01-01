"""Public Git repositories in coolify.json, with no named Git source or deploy key."""

import json

from ..bench import check, name, wait
from ..deployment import queue, verify
from ..running import host
from .test_compose_apps import git_http  # noqa: F401
from .test_config_resources import _apply, _document, _export, _link, _named, _plan, _project
from .test_running_releases import deployment_states
from .test_switches import dockerfile, publish


def _public(bench, address):
    """Keep the project and environment for the later export and import."""
    server = host(bench)
    project, environment = _project(bench)
    bench.step = "Register a public Git application without deploying it"
    app = bench.api("POST", "applications/public", 201, dict(
        project_uuid=project, environment_uuid=environment, server_uuid=server,
        git_repository=address, git_branch="main", build_pack="dockerfile", ports_exposes="8080",
        is_git_shallow_clone_enabled=False, instant_deploy=False, is_auto_deploy_enabled=False,
        autogenerate_domain=False, name=name(),
    ))["uuid"]
    return project, environment, app


def _source(row):
    check("source_type" in row and "source_id" in row, "The application did not report its Git source")
    if not row["source_type"] and row["source_id"] is None:
        return "direct"
    if str(row["source_type"]).split("\\")[-1].lower() == "githubapp" and row["source_id"] in (0, "0"):
        return "built-in GitHub"
    return "other"


def _apply_one(bench, environment, link, document, kind, path=None):
    plan = _plan(bench, environment, document)
    check(not plan["errors"], "The plan rejected the public Git application")
    changes = plan["changes"]
    check([change["kind"] for change in changes] == [kind], "Expected only one " + kind + " in the plan")
    if path:
        check(changes[0]["path"] == path, "Expected only a change to " + path)
    _apply(bench, link, document)


def _import(bench, project, environment, app, original):
    route = "applications/" + app
    saved = bench.api("GET", route)
    check(_source(saved) == original, "Unexpected source before export")
    link = _link(bench, project)
    document = _export(bench, environment, 1)
    entry = next(iter(document["resources"].values()))
    check(entry.get("source", {}).get("repository") == saved["git_repository"],
          "The export changed the repository before import")
    check(not any(entry["source"].get(key) for key in ("github_app", "gitlab_app", "gitea_app", "deploy_key")),
          "The export specified a named source or key")
    _apply_one(bench, environment, link, document, "import")
    check(_source(bench.api("GET", route)) == original, "The import alone changed the Git source")
    document["environments"]["production"].pop("import", None)
    return link, document, entry


def _prefix(logs, address):
    """Use the Git command or its error, never the source label or the deployment title."""
    if isinstance(logs, str):
        try:
            logs = json.loads(logs)
        except ValueError:
            return "unknown"
    if isinstance(logs, dict):
        logs = list(logs.values())
    if not isinstance(logs, list):
        return "unknown"
    result = "unknown"
    for row in logs:
        if not isinstance(row, dict) or row.get("sensitive"):
            continue
        for field in ("command", "output"):
            line = str(row.get(field) or "")
            if not any(word in line for word in ("ls-remote", "git clone", "fatal:", "unable to access")):
                continue
            if "github.com/" + address.removesuffix(".git") in line:
                return "yes"
            if address in line:
                result = "no"
    return result


def _deployment(bench, request, app, repo, marker, *, manual=False, control=False):
    saved = bench.api("GET", "applications/" + app)
    source = _source(saved)
    same = saved.get("git_repository") == repo.url
    if manual:
        job = queue(bench, app)
    else:
        # Creation and a repository change both queue the first deployment on apply.
        job = wait(lambda: next(iter(deployment_states(bench, app)), None),
                   f"the first deployment with source={source}", 30)

    def ended():
        row = bench.api("GET", "deployments/" + job)
        return None if row["status"] in ("queued", "pending", "in_progress") else row

    bench.step = "Check the public API control" if control else "Check the deployment after applying coolify.json"
    deployment = wait(ended, f"the end of the deployment with source={source}", 90)
    prefix = _prefix(deployment.get("logs"), repo.url)
    finished = deployment["status"] == "finished"
    # Only fixed categories leave this test. Never include a command, address or log line.
    label = "Public API" if control else "Config"
    result = (f"{label} source={source}, GitHub prefix={prefix}, "
              f"repository matches={same}, finished={finished}")
    with request.config.pluginmanager.getplugin("capturemanager").global_and_fixture_disabled():
        print(request.node.name.replace("test_", "").replace("_", "-") + " | " + result)
    check(finished and same and source == "direct" and prefix != "yes", result)
    verify(bench, app, marker)


def test_PRSS_99(bench, git_http, tmp_path, request):
    """Deploy the same public HTTP repository through the public API and through coolify.json."""
    marker = name()
    repo = publish(git_http, tmp_path, {"Dockerfile": dockerfile(), "index.html": marker})
    _, _, control = _public(bench, repo.url)
    _deployment(bench, request, control, repo, marker, manual=True, control=True)

    project, environment = _project(bench)
    link = _link(bench, project)
    title = name()
    document = _document({"site": {
        "type": "application", "name": title,
        "source": {"repository": repo.url, "branch": "main"},
        "build": {"pack": "dockerfile", "dockerfile_location": "/Dockerfile"},
        "ports": {"exposes": "8080"},
        "settings": {"is_git_shallow_clone_enabled": False, "is_auto_deploy_enabled": False},
    }})
    _apply_one(bench, environment, link, document, "create")
    app = _named(bench, "applications", title).split("/")[1]
    _deployment(bench, request, app, repo, marker)


def test_PRCR_01(bench, git_http, tmp_path, request):
    """Keep a public HTTP repository working after importing the application and editing only its description."""
    marker = name()
    repo = publish(git_http, tmp_path, {"Dockerfile": dockerfile(), "index.html": marker})
    project, environment, app = _public(bench, repo.url)
    _deployment(bench, request, app, repo, marker, manual=True, control=True)
    link, document, entry = _import(bench, project, environment, app, "direct")
    entry["description"] = name()
    _apply_one(bench, environment, link, document, "update", "description")
    check(bench.api("GET", "applications/" + app)["description"] == entry["description"],
          "The description was not saved")
    # A description change does not deploy. A fresh commit distinguishes the next release from the old one.
    marker = name()
    repo.publish({"index.html": marker})
    _deployment(bench, request, app, repo, marker, manual=True)


def test_PRCR_02(bench, git_http, tmp_path, request):
    """Switch from the built-in GitHub source to a public HTTP repository through coolify.json."""
    marker = name()
    repo = publish(git_http, tmp_path, {"Dockerfile": dockerfile(), "index.html": marker})
    # Register a synthetic GitHub repository only. The first deployment must use the fixture.
    project, environment, app = _public(bench, f"https://github.com/{name()}/{name()}")
    link, document, entry = _import(bench, project, environment, app, "built-in GitHub")
    check(not deployment_states(bench, app), "Import unexpectedly queued a deployment")
    entry["source"]["repository"] = repo.url
    _apply_one(bench, environment, link, document, "update", "source.repository")
    _deployment(bench, request, app, repo, marker)
