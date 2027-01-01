"""Check the settings and live state of resources copied on localhost."""

import re
from urllib.parse import urlsplit

from ..bench import check, docker, name, open_screen, wait
from ..deployment import create, set_marker
from ..running import IMAGE, host, inspect, proxy, running, service
from . import test_status as status
from .test_copies import (_clone, _mv_app_container, _mv_clone, _mv_compare_files, _mv_db_ready,
                          _mv_deploy, _mv_put_file, _mv_resumed, _mv_running_status, _storage)
from .test_page_actions import _named
from .test_page_create import _press
from .test_page_forms import field, settle, shown, visit
from .test_running_releases import (completed, deploy_release, image_tag, live_release, prepare,
                                    rollback_images, save, serves_in_container)
from .test_static_sites import _request
from .test_storage_backups import (IDLE, POSTGRES, _finished, _members, _object, _saved, _schedule,
                                   _valid_storage, _volume, _volume_run, _volume_schedule)


# app/Actions/Shared/CloneVolumeDataWithSourceStopped.php:179 and app/Jobs/ApplicationDeploymentJob.php:958
# backend/internal/jobs/team/transfer_volumes.go:308,340 and backend/internal/deploy/packs.go:106
def test_PRSS_83(bench):
    """Keep the live rollback image on the source after copying its volume data."""
    app, marker = prepare(bench)
    route = "applications/" + app
    _storage(bench, route, "/probe")
    stable = deploy_release(bench, app)
    serves_in_container(bench, stable, marker)
    candidate_tag = image_tag(bench, distinct=True)
    save(bench, app, docker_registry_image_tag=candidate_tag)
    candidate = deploy_release(bench, app, stable["Id"])
    serves_in_container(bench, candidate, "release-two-" + marker)
    check(candidate["Image"] != stable["Image"], "The two releases need different images")

    bench.step = "Roll back the source to the first image"
    result = bench.api("POST", route + "/rollback", 200, {"commit": "1"})
    completed(bench, result["deployment_uuid"])
    rolled = live_release(bench, app, previous=candidate["Id"])
    rollback_images(bench, app, "1")
    serves_in_container(bench, rolled, marker)
    check(rolled["Image"] == stable["Image"], "The rollback did not restore the first release")
    _mv_put_file(rolled, marker)
    _mv_running_status(bench, route)

    copy = _mv_clone(bench, route)
    resumed = _mv_resumed(bench, rolled, lambda: _mv_app_container(route))
    changed = resumed["Image"] == candidate["Image"]
    serves_in_container(bench, resumed, ("release-two-" if changed else "") + marker)
    copied = _mv_deploy(bench, copy)
    _mv_compare_files(bench, resumed, copied, marker)
    bench.step = "Compare the source release before and after the volume copy"
    check(resumed["Image"] == stable["Image"],
          f"The data was copied. The source now serves the release that was rolled back={changed}")


def _dashboard_copy(bench, page, project, env, target, collection):
    visit(bench, page, f"/project/{project}/environment/{env}/clone")
    bench.step = f"Clone to a new {target} on localhost without copying volume data"
    title = name()
    field(page, "New name").fill(title)
    choices = page.locator("button.clone-destinations-table-grid").filter(has_text="localhost")
    shown(choices, "the localhost destination").click()
    settle(page)
    _press(page, "Clone to " + target)
    if target == "project":
        project = wait(lambda: _named(bench.api("GET", "projects"), title), "the cloned project", 30)["uuid"]
        title = "production"
    env = wait(lambda: _named(bench.api("GET", f"projects/{project}/environments"), title),
               "the copied environment", 30)["uuid"]
    rows = wait(lambda: bench.api("GET", f"projects/{project}/{env}").get(collection),
                "the copied resource in its new environment", 30)
    check(len(rows) == 1, "The new environment should contain one copy")
    return rows[0]["uuid"]


# app/Livewire/Project/CloneMe.php:288 and app/Jobs/CheckMissingDatabaseBackupsJob.php:44
# backend/internal/cloneresource/cloneresource.go:272
def test_PRSS_84(bench, page):
    """Keep the backup settings but start with no last backup time when cloning to a project."""
    where = status._location(bench)
    route = "databases/" + bench.api("POST", "databases/postgresql", 201, where | {"image": POSTGRES})["uuid"]
    bench.api("POST", route + "/start", 200, {})
    storage, bucket = _valid_storage(bench)
    _mv_db_ready(bench, route, "postgresql")
    _mv_running_status(bench, route)
    settings = dict(enabled=True, frequency="0 3 1 * *", missing_backup_notification_days=7,
                    save_s3=True, s3_storage_uuid=storage, database_backup_retention_amount_locally=2,
                    database_backup_retention_amount_s3=5)
    schedule = _schedule(bench, route, **settings)
    execution = _finished(bench, schedule)
    check(_object(bucket, execution["filename"]).startswith(b"PGDMP"), "The source S3 dump is missing")
    original = _saved(bench, route, schedule)
    check(original.get("last_execution_at") and all(original.get(k) == v for k, v in settings.items()),
          "The source schedule did not record the run and its settings")

    copy = _dashboard_copy(bench, page, where["project_uuid"], where["environment_uuid"], "project", "postgresqls")
    check(route != "databases/" + copy, "The project still lists the original database")
    bench.step = "Compare the copied schedule with its empty execution history"
    rows = bench.api("GET", f"databases/{copy}/backups")
    check(len(rows) == 1 and rows[0]["uuid"] != original["uuid"], "Expected an independent backup schedule")
    saved = rows[0]
    changed = [key for key, value in settings.items() if saved.get(key) != value]
    check(not changed, "Copied backup settings changed " + ", ".join(changed))
    check(saved["executions"] == [], "The copied database already has backup executions")
    check(not saved["last_execution_at"],
          "The new project has no backup executions. Its schedule reports a last backup time. "
          f"Matches the source={saved['last_execution_at'] == original['last_execution_at']}")


_ALIAS_CLIENT = """
import http.client
import socket
import sys

alias, original, copy = sys.argv[1:]
addresses = socket.getaddrinfo(alias, 8080, socket.AF_INET, socket.SOCK_STREAM)
for address in sorted({item[4][0] for item in addresses}):
    client = http.client.HTTPConnection(address, 8080, timeout=3)
    client.request("GET", "/", headers={"Host": alias})
    reply = client.getresponse()
    value = reply.read().decode() if reply.status == 200 else None
    print("source" if value == original else "copy" if value == copy else "unknown")
    client.close()
"""


def _alias_replies(alias, original, copy):
    # Ask Docker for every address so the result does not depend on DNS order.
    return set(docker("run", "--rm", "--network", "coolify", IMAGE, "python", "-c",
                      _ALIAS_CLIENT, alias, original, copy).splitlines())


# bootstrap/helpers/applications.php:610,654 and app/Jobs/ApplicationDeploymentJob.php:6130
# backend/internal/cloneresource/application.go:61,121 and backend/internal/deploy/compose_file.go:38
def test_PRSS_85(bench, page):
    """Keep requests to the original network alias on the original app after cloning an environment."""
    host(bench)
    project, app, path, original = create(bench)
    alias, changed = name(), name()
    save(bench, app, custom_network_aliases=alias)
    source = deploy_release(bench, app)
    serves_in_container(bench, source, original)
    bench.step = "Request the internal alias from a separate container on the same Docker network"
    check(_alias_replies(alias, original, changed) == {"source"}, "The alias did not serve just the original")

    copy = _dashboard_copy(bench, page, project, path.split("/")[4], "environment", "applications")
    check(copy != app, "The environment did not receive a separate application")
    set_marker(bench, copy, changed)
    clone = deploy_release(bench, copy)
    serves_in_container(bench, clone, changed)
    serves_in_container(bench, source, original)
    bench.step = "Request every address that Docker now returns for the original alias"
    replies = _alias_replies(alias, original, changed)
    check(replies == {"source"}, f"Original alias serves original={'source' in replies}, "
          f"serves cloned environment={'copy' in replies}")


# bootstrap/helpers/services.php:725,792,802
# backend/internal/cloneresource/service.go:26,51,148
def test_PRSS_86(bench):
    """Keep the S3 volume backup schedule when copying a running Compose service and its data."""
    storage, bucket = _valid_storage(bench)
    route, [initial] = service(bench, f"""services:
  web:
    image: {IDLE}
    command: sleep 86400
    init: true
    volumes:
      - records:/probe
volumes:
  records: {{}}
""", "web")
    marker, tag = name(), name()
    _mv_put_file(initial, marker)
    _mv_running_status(bench, route)
    bench.step = "Save a tag and a task for comparison with the backup schedule"
    bench.api("POST", route + "/tags", 201, {"tag_name": tag})
    task = dict(name=name(), command="cat /probe/marker", container="web", frequency="0 3 1 * *", enabled=False)
    bench.api("POST", route + "/scheduled-tasks", 201, task)
    path = _volume(bench, route, "/probe")
    settings = dict(enabled=True, frequency="0 3 1 * *", retention_amount_locally=2, retention_amount_s3=5)
    _volume_schedule(bench, path, storage, **settings)
    archive = _volume_run(bench, path)
    check(_members(_object(bucket, archive["filename"])).get("marker") == marker.encode(),
          "The source S3 backup did not contain the live file")
    original = bench.api("GET", path)
    initial = running(bench, "web-" + route.split("/")[1])
    _mv_running_status(bench, route)

    copy = _mv_clone(bench, route)
    resumed = _mv_resumed(bench, initial, lambda: inspect("web-" + route.split("/")[1]))
    bench.api("POST", copy + "/start", 200, {})
    cloned = running(bench, "web-" + copy.split("/")[1])
    _mv_compare_files(bench, resumed, cloned, marker)
    bench.step = "Read the new volume's own schedule after checking the data in both containers"
    tag_kept = any(row["name"] == tag for row in bench.api("GET", copy + "/tags"))
    tasks = bench.api("GET", copy + "/scheduled-tasks")
    task_kept = len(tasks) == 1 and all(tasks[0].get(k) == v for k, v in task.items())
    check(bench.api("GET", path)["uuid"] == original["uuid"], "The source lost its backup schedule")
    response = bench.http.get(_volume(bench, copy, "/probe"))
    check(response.status_code == 200,
          f"Data copied, tag kept={tag_kept}, task kept={task_kept}. Copy's volume schedule HTTP {response.status_code}")
    saved = response.json() or {}
    check(saved.get("uuid") and saved["uuid"] != original["uuid"] and saved.get("save_s3")
          and saved.get("s3_storage_uuid") == storage
          and all(saved.get(k) == v for k, v in settings.items()),
          "The service copy has no independent schedule with the original storage and retention")


def _domain_page(bench, hostname, pages):
    bench.step = "Identify the page served by the domain through the localhost proxy"

    def reply():
        response = _request("http://127.0.0.1/", hostname)
        if response is not None and response.status_code == 200 and response.text.strip() in pages:
            return response.text.strip()
        return None

    return wait(reply, "one of the two test pages through the domain", 30)


# bootstrap/helpers/applications.php:605, app/Support/DomainPortOverrides.php:43 and bootstrap/helpers/docker.php:1440
# backend/internal/cloneresource/application.go:56 and backend/internal/application/routes.go:126
def test_PRSS_87(bench):
    """Keep the selected internal port when a clone gets a new domain for a two-port application."""
    proxy(bench)
    stats, site = name(), name()
    dockerfile = f"""FROM {IDLE}
RUN mkdir /stats /site && echo {stats} > /stats/index.html && echo {site} > /site/index.html
EXPOSE 8081 8080
CMD ["sh", "-c", "python -m http.server 8081 --directory /stats & exec python -m http.server 8080 --directory /site"]
"""
    route = status._app(bench, status._location(bench), dockerfile=dockerfile)
    original = name() + ".example.test"
    save(bench, route.split("/")[1], ports_exposes="8081,8080", domains=f"http://{original}:8080",
         is_force_https_enabled=False, is_container_label_readonly_enabled=True)
    status._deployment(bench, route)
    check(_domain_page(bench, original, {site, stats}) == site, "The original domain did not serve the site")

    copy = _clone(bench, route)
    settings = bench.api("GET", copy)
    hostname = urlsplit(settings.get("fqdn") or "").hostname
    check(hostname and hostname != original, "The copy did not get a separate domain")
    check(settings.get("ports_exposes") == "8081,8080", "The copy changed the two exposed ports")
    status._deployment(bench, copy)
    current = _domain_page(bench, hostname, {site, stats})
    check(_domain_page(bench, original, {site, stats}) == site, "The original domain changed after cloning")
    check(current == site, "The generated domain serves the statistics page on 8081. The source serves the site on 8080")


def _offers_retry(page, where, route):
    base = f"/project/{where['project_uuid']}/environment/{where['environment_uuid']}"
    open_screen(page, base + "/application/" + route.split("/")[1])
    actions = page.get_by_role("button", name=re.compile(r"^(Retry deployment|Deploy)$")).filter(visible=True)
    return "Retry deployment" in shown(actions, "the application deployment button").inner_text()


# bootstrap/helpers/applications.php:610 and resources/views/livewire/project/application/heading.blade.php:214
# backend/internal/cloneresource/application.go:61 and resources/js/inertia/components/resource/ResourceLayout.svelte:331
def test_PRSS_88(bench, page):
    """Keep the restart limit without copying a crash warning to an application that never ran."""
    where = status._location(bench)
    dockerfile = f"""FROM {status.NGINX}
ENTRYPOINT []
CMD ["sh", "-ec", "while [ ! -f /tmp/probe-crash ]; do sleep 1; done; exit 17"]
"""
    route = status._app(bench, where, dockerfile=dockerfile, max_restart_count=2)
    status._deployment(bench, route)
    [container] = status._containers(bench, route)
    status._status(bench, route, "running")
    bench.step = "Let the source reach its configured limit of two crash restarts"
    status._docker("exec", container, "touch", "/tmp/probe-crash")

    def stopped():
        row = bench.api("GET", route)
        return row if row.get("restart_limit_reached") and row["status"].startswith("exited") else None

    source = wait(stopped, "Coolify to stop the source at its restart limit", 100)
    check(status._docker_state(bench, container, "exited")["RestartCount"] >= 2,
          "Docker did not record two restarts of the source")
    check(_offers_retry(page, where, route), "The source does not offer Retry deployment")

    copy = _clone(bench, route)
    bench.step = "Open the new application before its first deployment"
    original_view = bench.api("GET", copy)
    retry = _offers_retry(page, where, copy)
    check(not bench.api("GET", "deployments/" + copy)["deployments"]
          and not status._app_containers(copy, all_states=True), "The copy already had a deployment or a container")
    current = bench.api("GET", copy)
    check(current["max_restart_count"] == source["max_restart_count"] == 2, "The copy lost the restart limit")
    check(not retry and not current["restart_count"] and not current["restart_limit_reached"],
          f"No deployments. Retry deployment shown={retry}, source count copied="
          f"{current['restart_count'] == source['restart_count']}, limit reached before opening="
          f"{original_view['restart_limit_reached']}, after={current['restart_limit_reached']}")
