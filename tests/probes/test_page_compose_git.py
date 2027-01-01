"""Check the dashboard after a delayed Git Compose load."""
from contextlib import ExitStack, suppress

from ..bench import CheckFailed, check, wait
from ..deployment import queue
from .test_compose_git import (
    COMPOSE, _hold_first_git_request, _loader_wait, _old_compose_returned, _parts,
    _publish, _terminal, git, git_http, register, web,
)
from .test_page_forms import visit


OLD = "prior-web"
NEW = "next-web"


def _branch_during_load(bench, repo, git_http, tmp_path, project, environment, fixtures):
    gate = fixtures.enter_context(_hold_first_git_request(bench, repo, git_http, tmp_path, delay=5))
    app = register(bench, repo, project_uuid=project, environment_uuid=environment)
    _loader_wait(bench, gate)
    route = f"applications/{app}"
    bench.step = "Change the Git branch while the first Git read is delayed five seconds"
    bench.api("PATCH", route, 200, {"git_branch": "replacement"})
    _old_compose_returned(bench, app, OLD)
    return app


def _api_view(bench, app):
    data = bench.api("GET", f"applications/{app}")
    check(data["git_branch"] == "replacement", "The application did not retain the selected branch")
    raw = data.get("docker_compose_raw") or ""
    domains = data.get("docker_compose_domains")
    check(not domains or domains in ("{}", "[]", "null"), "The API returned an unexpected assigned domain")
    return _service_in(raw)


def _service_in(text):
    names = [name for name in (OLD, NEW) if name in text]
    return names[0] if len(names) == 1 else "unknown"


def _compose_view(page):
    toggle = page.get_by_role("button", name="Show raw compose", exact=True)
    if toggle.count() and toggle.first.is_visible():
        toggle.first.click(timeout=5000)
    editor = page.locator(".monaco-editor:visible .view-lines")
    page.wait_for_function(
        """() => [...document.querySelectorAll('.monaco-editor .view-lines')]
                   .some(node => node.getClientRects().length &&
                       /prior-web|next-web/.test(node.innerText))""", timeout=7000)
    return _service_in(" ".join(editor.all_inner_texts()))


def _domain_choices(bench, page, url):
    visit(bench, page, url + "/domains")
    bench.step = "Read the service choices in the Add domain dialog"
    page.get_by_role("button", name="Add domain", exact=True).first.click(timeout=5000)
    page.locator("button[id^=newDomainService][aria-haspopup=listbox]:visible").first.click(timeout=5000)
    choices = page.get_by_role("option").filter(visible=True)
    choices.first.wait_for(timeout=5000)
    return _service_in(" ".join(choices.all_inner_texts()))


def test_PRCQ_43(bench, page, git_http, tmp_path):
    """Show the selected Git branch's Compose file and domain targets after a delayed load."""
    with ExitStack() as fixtures:
        _check_branch_views(bench, page, git_http, tmp_path, fixtures)


def _check_branch_views(bench, page, git_http, tmp_path, fixtures):
    repo = _publish(bench, git_http, tmp_path, {COMPOSE: "services:\n" + web(service=OLD)})
    git("-C", repo.checkout, "checkout", "-b", "replacement")
    (repo.checkout / COMPOSE).write_text("services:\n" + web(service=NEW), encoding="utf-8")
    git("-C", repo.checkout, "commit", "-am", "Rename Compose service")
    git("-C", repo.checkout, "update-server-info")
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    prefix = f"/project/{project}/environment/{environment}/application"

    app = _branch_during_load(bench, repo, git_http, tmp_path, project, environment, fixtures)
    url = f"{prefix}/{app}"
    api_before = _api_view(bench, app)
    visit(bench, page, url)
    bench.step = "Read the Compose file shown by the dashboard"
    editor_before = _compose_view(page)
    choices_before = _domain_choices(bench, page, url)
    bench.step = "Deploy without changing the branch, Compose file or domains"
    deployed = _terminal(bench, queue(bench, app), 30)["status"]
    runs_new = bool(_parts(app, NEW)) and not _parts(app, OLD)
    api_after_deploy = _api_view(bench, app)

    reload_path = tmp_path / "reload"
    reload_path.mkdir()
    other = _branch_during_load(bench, repo, git_http, reload_path, project, environment, fixtures)
    other_url = f"{prefix}/{other}"
    reload_before = _api_view(bench, other)
    visit(bench, page, other_url)
    bench.step = "Reload Compose on the second application without deploying it"
    page.get_by_role("button", name="Reload compose", exact=True).click(timeout=5000)
    with suppress(CheckFailed):
        wait(lambda: _api_view(bench, other) == NEW, "the current branch after Reload compose", 8)
    api_after_reload = _api_view(bench, other)
    visit(bench, page, other_url)
    editor_after_reload = _compose_view(page)
    choices_after_reload = _domain_choices(bench, page, other_url)
    bench.step = "Compare the initial views, the unchanged deployment and the explicit reload"
    check(api_before == editor_before == choices_before == NEW and deployed == "finished" and runs_new and
          api_after_reload == editor_after_reload == choices_after_reload == NEW,
          f"Initial API/editor/domain choices: {api_before}/{editor_before}/{choices_before}. "
          f"Unchanged deployment: {deployed}. Ran only the new service: {runs_new}. API after deploy: {api_after_deploy}. "
          f"Separate app before reload: {reload_before}. "
          f"After Reload compose, API/editor/domain choices: "
          f"{api_after_reload}/{editor_after_reload}/{choices_after_reload}")
