"""Check the data and pages left after restarting a database or Compose service.

Source predictions for PHP v4.8.0-rc.2 and Go origin/laravel-go.
PHP actions are in app/Actions/. Go paths start in backend/internal/.

46. Select PostgreSQL 17 before first use of a database created for 18.
    The default mount is chosen only at creation. PHP app/Models/StandalonePostgresql.php:112-133
    and app/Http/Controllers/Api/DatabasesController.php:1035. Go apiwrite/hooks_standalone_databases.go:113-121.
47. Start 17 from a registry with a port. The first number after a colon
    can be the port. PHP StandalonePostgresql.php:117-125. Go hooks_standalone_databases.go:91-108.
    In both cases the 17 image can put data in a separate volume under the
    saved mount. Restart should keep the row. Removing the container can
    detach that volume. PHP Database/StartPostgresql.php:228-245. Go dbstart/start.go:124-126,225-231.
48. After another service updates the local tag, Restart current version
    should keep the first page. Both recreate from the tag. PHP Service/StartService.php:68-87,143-148.
    Go jobs/deploysvc/start.go:135-154,343-357.
49. A failed pull should leave changes pending. Both record the configuration
    before the pull. PHP Service/StartService.php:40-41,58-60. Go jobs/deploysvc/start.go:92-95,126-128.
50. Deploy one of two changed parts. The other should stay pending. Both
    record the whole service. PHP Service/DeployServiceApplication.php:29-30,60-70.
    Go jobs/deploysvc/start.go:190-195,215-222.
51. A failed pull should leave the old PostgreSQL settings in use on reload.
    Both overwrite the mounted file first. PHP Database/StartPostgresql.php:98,181-189,224,375.
    Go dbstart/engines.go:113-116,162-177 and dbstart/start.go:43-44,103-124.

Dashboard references under resources/views/livewire/project/ for PHP and
resources/js/inertia/components/resource/ for Go.
46, 47, 51. database/postgresql/general.blade.php:17-18,105-110 and
    sections/DatabaseGeneral.svelte:64-65,81,552 offer an image and a custom configuration.
48. service/heading.blade.php:169-179 and ResourceLayout.svelte:414-429
    distinguish Restart current version from Pull latest and restart.
49, 50. The warning uses the saved configuration. PHP shared/configuration-checker.blade.php:30-43,
    app/Livewire/Project/Shared/ConfigurationChecker.php:119 and app/Models/Service.php:180-198.
    Go ConfigurationChecker.svelte:31-39, backend/handlers/web/resources/live.go:245-261
    and servicefiles/pending.go:22-36,49-53. These checks compare that stored value
    with a successful deployment of the same edits. They do not open the dashboard.
"""

import os
import re
import time

import httpx
import pytest

from ci.security import postgres_query, sqlite_query

from ..bench import CheckFailed, check, name, wait
from ..deployment import encoded
from ..running import host, inspect
from . import test_service_edits as edits
from .test_compose_apps import docker_checked
from .test_running_databases import _query
from .test_running_releases import in_container

PG17 = "postgres:17.6-alpine"
TERMINAL = ("finished", "error", "failed", "cancelled", "closed", "killed")


@pytest.fixture(scope="module")
def registry(instance):
    instance.step = "Start a dedicated registry on the disposable runner"
    container = name()
    docker_checked("Registry container failed to start", "run", "-d", "--name", container,
                   "-p", "127.0.0.1:18576:5000", "registry:2.8.3")

    def ready():
        try:
            return httpx.get("http://127.0.0.1:18576/v2/", timeout=2, trust_env=False).status_code == 200
        except httpx.TransportError:
            return False

    try:
        wait(ready, "the local registry to answer", 15)
        yield "localhost:18576/"
    finally:
        docker_checked("Registry removal failed", "rm", "-f", "-v", container)


def _saved(route, sql):
    uuid = route.split("/")[1]
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", uuid), "Unexpected resource ID format")
    sql = sql.format(uuid=uuid)
    return sqlite_query(sql) if os.environ["DATABASE"] == "sqlite" else postgres_query(sql, "coolify")


def _status(bench, route):
    state = (bench.api("GET", route).get("status") or "").split(":")[0]
    return state if state in ("running", "exited", "degraded", "starting", "restarting", "stopped") else "other"


def _sql(container, statement):
    return _query(container, 'PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" '
                  '-d "$POSTGRES_DB" -XAtq -v ON_ERROR_STOP=1 -c "$1"', statement)


def _queued_action(bench, route, action, *, part=None):
    # Database and single-part actions queue work without returning an activity ID.
    # The part action records its activity against the parent service.
    sql = ("SELECT id, properties->>'status' FROM activity_log "
           "WHERE properties->>'type_uuid'='{uuid}'")
    if not part:
        sql += " AND properties->>'operation'='database-start'"
    sql += " ORDER BY id DESC LIMIT 1"
    previous = _saved(route, sql)
    bench.api("POST", (part or route) + "/" + action, 200, {"latest": True} if part else {})
    label = "Service part" if part else "Database"

    def ended():
        rows = _saved(route, sql)
        if rows and (not previous or rows[0][0] != previous[0][0]):
            state = rows[0][1]
            if state in TERMINAL:
                return state
            bench.step = f"{label} {action} activity " + (state if state in ("queued", "in_progress") else "other")
        else:
            bench.step = f"{label} {action} accepted with no new activity yet"

    return wait(ended, "the activity to end", 45)


def _postgres(bench, image, *, change_image=False, **settings):
    server = host(bench)
    data = dict(name=name(), project_uuid=bench.project(), environment_name="production",
                server_uuid=server, instant_deploy=False, image=image, **settings)
    bench.step = "Create a stopped PostgreSQL database"
    route = "databases/" + bench.api("POST", "databases/postgresql", 201, data)["uuid"]
    uuid = route.split("/")[1]
    if change_image:
        bench.step = "Select PostgreSQL 17 before the first start"
        check(not inspect(uuid), "The database already had a container before the image change")
        bench.api("PATCH", route, 200, {"image": PG17})
    bench.step = "Start PostgreSQL 17 for the first time"
    result = _queued_action(bench, route, "start")
    check(result == "finished", f"First start {result}, API {_status(bench, route)}")
    version = wait(lambda: _sql(uuid, "SHOW server_version_num"), "PostgreSQL to accept TCP connections", 25)
    check(version.startswith("17"), "The first connection was to a different PostgreSQL major version")
    row = inspect(uuid)
    check(row, "First start finished but the database container disappeared")
    return route, row


def _volume(row):
    # The most specific mount wins when there is also a parent volume.
    path = "/var/lib/postgresql/data"
    mounts = [m for m in row["Mounts"] if path == m["Destination"] or path.startswith(m["Destination"] + "/")]
    return max(mounts, key=lambda m: len(m["Destination"]), default={}).get("Name")


def _restart_with_row(bench, route, old):
    uuid = route.split("/")[1]
    bench.step = "Commit one row and read it from a new connection"
    statement = "SELECT count(*) FROM public.restart_check WHERE id=17"
    check(_sql(uuid, "CREATE TABLE public.restart_check(id int PRIMARY KEY); "
                     "INSERT INTO public.restart_check VALUES (17)") is not None
          and _sql(uuid, statement) == "1", "The test row was unreadable before restart")
    check(_sql(uuid, "SHOW data_directory") == "/var/lib/postgresql/data",
          "The test image uses a different data directory")
    time.sleep(10)  # Keep the first start clear of the separate overlap case PRDB-10.
    bench.step = "Restart PostgreSQL 17 with no edits"
    state = _queued_action(bench, route, "restart")
    check(state == "finished", f"Restart {state}, API {_status(bench, route)}")
    bench.step = "Read the same table after restart"
    exists = wait(lambda: _sql(uuid, "SELECT to_regclass('public.restart_check') IS NOT NULL"),
                  "a SQL reply after restart", 25)
    current = inspect(uuid)
    check(current, "SQL replied but the database container disappeared")
    count = _sql(uuid, statement) if exists == "t" else "0"
    result = {"1": "present", "0": "missing", None: "query failed"}.get(count, "unexpected count")
    same = old["Image"] == current["Image"]
    parent = any(m["Destination"] == "/var/lib/postgresql" for m in old["Mounts"])
    check(same and result == "present", f"Restart {state}, API {_status(bench, route)}, SQL online, "
          f"same image {same}, container replaced {old['Id'] != current['Id']}, parent mounted {parent}, "
          f"data volume changed {_volume(old) != _volume(current)}, table present {exists == 't'}, row {result}")


def test_PRSJ_46(bench):
    """Keep the row after selecting PostgreSQL 17 before first use and restarting 17."""
    route, old = _postgres(bench, "postgres:18.1-alpine", change_image=True)
    _restart_with_row(bench, route, old)


def test_PRSJ_47(bench, registry):
    """Keep the row when restarting PostgreSQL 17 from a registry with a port."""
    bench.step = "Mirror the unchanged PostgreSQL 17 image on the runner"
    mirror = registry + PG17
    docker_checked("PostgreSQL image pull failed", "pull", PG17)
    docker_checked("PostgreSQL tag failed", "tag", PG17, mirror)
    docker_checked("PostgreSQL mirror push failed", "push", mirror)
    route, old = _postgres(bench, mirror)
    _restart_with_row(bench, route, old)


def _publish(bench, reference, release):
    bench.step = f"Publish the {release} page in the local registry"
    docker_checked("Fixture build failed", "build", "--build-arg", f"FIXTURE_PREFIX={release}-",
                   "-t", reference, "fixtures")
    docker_checked("Fixture push failed", "push", reference)


def _compose(web, api=None):
    def part(key, image):
        return f"  {key}:\n    image: '{image}'\n    environment:\n      TEST_MARKER: page\n"

    return "services:\n" + part("web", web) + (part("api", api) if api else "")


def _container(route, part):
    return inspect(part + "-" + route.split("/")[1])


def _page(route, part="web"):
    row = _container(route, part)
    if not row:
        return "missing"
    if not row["State"]["Running"]:
        return "stopped"
    text = in_container(row, "wget", "-T", "2", "-qO-", "http://127.0.0.1:8080/")
    if text is None:
        return "no reply"
    return {"first-page": "first", "second-page": "second"}.get(text, "other")


def _reply(route, part="web"):
    # The start activity can finish before the HTTP listener is ready.
    def ready():
        page = _page(route, part)
        return page if page in ("first", "second", "other") else None

    try:
        return wait(ready, "the page to answer", 8)
    except CheckFailed:
        return _page(route, part)


def _service_action(bench, route, action="restart", *, latest=False):
    payload = {"latest": True} if latest else {}
    activity = bench.api("POST", route + "/" + action, 200, payload)["activity_id"]

    def ended():
        state = bench.api("GET", f"{route}/activities/{activity}").get("status")
        if state in TERMINAL:
            return state
        bench.step = f"Service {action} activity " + (state if state in ("queued", "in_progress") else "other")

    return wait(ended, "the service activity to end", 40)


def _start_service(bench, image, *, pair=False):
    route = edits._stopped(bench, _compose(image, image if pair else None))
    bench.step = "Start the service and check the first release"
    state = _service_action(bench, route, "start")
    for part in (("web", "api") if pair else ("web",)):
        page = _reply(route, part)
        check(state == "finished" and page == "first", f"Start {state}, {part} page {page}")
    return route


def test_PRSJ_48(bench, registry):
    """Keep the current version when another service has pulled a newer build of the same tag."""
    tag = registry + name() + ":stable"
    _publish(bench, tag, "first")
    a = _start_service(bench, tag)
    b = _start_service(bench, tag)
    original = _container(a, "web")
    check(original, "Service A lost its container before B pulled the new image")
    first = original["Image"]
    _publish(bench, tag, "second")
    # Publishing on this same machine also changed the local tag. Restore it
    # so the next change on the server is the user's Pull latest on B.
    docker_checked("Could not restore the first local tag", "tag", first, tag)
    bench.step = "Pull latest and restart B while leaving A alone"
    pulled = _service_action(bench, b, latest=True)
    before, other = _reply(a), _reply(b)
    check(pulled == "finished" and (before, other) == ("first", "second"),
          f"B pull {pulled}, A page {before}, B page {other}")
    bench.step = "Restart current version on A without a pull"
    result = _service_action(bench, a)
    page = _reply(a)
    current = _container(a, "web")
    same = bool(current and current["Image"] == first)
    check(result == "finished" and page == "first" and same,
          f"B pulled second, A served first before restart, restart {result}, "
          f"A page {page}, same image {same}, API {_status(bench, a)}")


def _applied(route):
    # Compare only the saved state used by the dashboard. Never log the value.
    rows = _saved(route, "SELECT config_hash FROM services WHERE uuid='{uuid}'")
    check(rows and rows[0][0], "The service has no saved deployment configuration")
    return rows[0][0]


def _finish_pair(bench, route, expected, baseline, interim, observation):
    bench.step = "Apply the same Compose file to the whole service and compare both pages"
    state = _service_action(bench, route, latest=True)
    web, api = _reply(route), _reply(route, "api")
    complete = _applied(route)
    detail = (f"{observation}. Whole restart {state}, web {web}, api {api}, "
              f"saved state changed from first {complete != baseline}, "
              f"already marked fully applied {interim == complete}")
    check(state == "finished" and (web, api) == expected and complete != baseline and interim != complete, detail)


def test_PRSJ_49(bench, registry):
    """Keep the image edit pending if Pull latest and restart fails on one service part."""
    repo = registry + name()
    first, missing = repo + ":one", repo + ":two"
    _publish(bench, first, "first")
    route = _start_service(bench, first, pair=True)
    baseline = _applied(route)
    old = _container(route, "api")
    check(old, "The api container disappeared before the image edit")
    edits._edit(bench, route, _compose(first, missing))
    saved = _applied(route)
    bench.step = "Pull latest while the requested api tag is missing"
    state = _service_action(bench, route, latest=True)
    web, api = _reply(route), _reply(route, "api")
    current = _container(route, "api")
    same = bool(current and current["Id"] == old["Id"])
    interim = _applied(route)
    observation = (f"Pull {state}, web {web}, api {api}, original api container {same}, "
                   f"API {_status(bench, route)}, applied state changed on save {saved != baseline}")
    check(state in ("error", "failed") and (web, api) == ("first", "first") and same, observation)
    _publish(bench, missing, "second")
    _finish_pair(bench, route, ("first", "second"), baseline, interim, observation)


def test_PRSJ_50(bench, registry):
    """Keep the second part pending after deploying only the first of two changed parts."""
    repo = registry + name()
    first, second = repo + ":one", repo + ":two"
    _publish(bench, first, "first")
    route = _start_service(bench, first, pair=True)
    baseline = _applied(route)
    _publish(bench, second, "second")
    edits._edit(bench, route, _compose(second, second))
    saved = _applied(route)
    part = edits._part(bench, route, "web")
    bench.step = "Deploy only web and read both pages"
    state = _queued_action(bench, route, "start", part=part)
    web, api = _reply(route), _reply(route, "api")
    interim = _applied(route)
    observation = (f"Web deploy {state}, web {web}, api {api}, API {_status(bench, route)}, "
                   f"applied state changed on save {saved != baseline}")
    check(state == "finished" and (web, api) == ("second", "first"), observation)
    _finish_pair(bench, route, ("second", "second"), baseline, interim, observation)


def test_PRSJ_51(bench, registry):
    """Keep the original PostgreSQL settings on reload after the new image pull fails."""
    def config(size):
        return encoded(f"listen_addresses = '*'\nwork_mem = '{size}MB'\n")

    def setting(container):
        result = _sql(container, "SHOW work_mem")
        return result if result in ("5MB", "9MB") else "offline" if result is None else "other"

    route, old = _postgres(bench, PG17, postgres_conf=config(5))
    uuid = route.split("/")[1]
    before = setting(uuid)
    check(before == "5MB", f"Initial work_mem {before}")
    time.sleep(10)  # Avoid the overlap covered by PRDB-10.
    bench.step = "Change work_mem and restart with a missing PostgreSQL image tag"
    bench.api("PATCH", route, 200, {"image": registry + "postgres:17.6-missing", "postgres_conf": config(9)})
    result = _queued_action(bench, route, "restart")
    row = inspect(uuid)
    same = bool(row and row["Id"] == old["Id"])
    current = setting(uuid)
    observation = f"Restart {result}, original container {same}, API {_status(bench, route)}, work_mem {current}"
    check(result in ("error", "failed") and same and current != "offline", observation)
    bench.step = "Reload the surviving PostgreSQL server and read work_mem in a new connection"
    loaded = _sql(uuid, "SELECT pg_conf_load_time()")
    check(loaded and _sql(uuid, "SELECT pg_reload_conf()") == "t", observation + ", reload request failed")
    wait(lambda: (stamp := _sql(uuid, "SELECT pg_conf_load_time()")) and stamp != loaded,
         "PostgreSQL to finish the reload", 10)
    after = setting(uuid)
    bench.step = f"Restore the original settings after reload showed {after}"
    bench.api("PATCH", route, 200, {"image": PG17, "postgres_conf": config(5)})
    time.sleep(10)  # Keep the recovery separate from the failed restart.
    retry = _queued_action(bench, route, "restart")
    try:
        wait(lambda: _sql(uuid, "SELECT 1") == "1", "SQL after retry", 15)
    except CheckFailed:
        raise CheckFailed(f"{observation}, after reload {after}, restored settings restart {retry}, SQL offline") from None
    recovered = setting(uuid)
    check(current == after == recovered == "5MB" and retry == "finished",
          f"{observation}, after reload {after}, restored settings restart {retry}, work_mem {recovered}")
