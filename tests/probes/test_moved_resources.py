"""Check what stays connected when a user reorganizes projects on localhost."""

from urllib.parse import urlsplit

from ..bench import check, docker, name, open_screen, wait
from ..deployment import DOCKERFILE, create, queue, set_marker, verify
from ..running import host, redeploy, running
from .test_config_children import _application
from .test_config_resources import _apply, _document, _export, _link, _named, _plan, _project
from .test_copies import _clone
from .test_page_actions import _named as _find_by_name, _running_app
from .test_page_create import _press
from .test_page_forms import field, settle, shown, visit
from .test_queue import _held, _one_build, _queued
from .test_running_databases import REDIS
from .test_running_variables import built_values, completed, read_build, ref, save, shared


def _linked(bench, key, resource):
    project, env = _project(bench)
    link = _link(bench, project)
    document = _document({key: resource})
    _apply(bench, link, document)
    bench.step = "Check the resource key before changing projects"
    saved = _export(bench, env, 1)["resources"].get(key)
    check(saved and saved["type"] == resource["type"] and saved.get("name") == resource["name"],
          "The original export did not contain the named resource under its file key")
    return f"projects/{project}/{env}", env, link, document


def _paused_cache(bench):
    host(bench)
    title = name()
    source, env, link, _ = _linked(bench, "cache", {"type": "redis", "image": REDIS, "name": title})
    route = _named(bench, "databases", title)
    bench.step = "Pause sync to allow edits to the source database"
    bench.api("POST", f"config/links/{link}/suspend", 200, {})
    return source, env, route


def _ids(bench, environment, kind):
    return {row["uuid"] for row in bench.api("GET", environment).get(kind) or []}


def test_PRSS_77(bench):
    """Keep both resources in the export when a moved database and an application use the same file key."""
    source, _, database = _paused_cache(bench)
    target, env, _, document = _linked(bench, "cache", _application(name=name()))
    bench.step = "Check the target application and the plan before moving Redis"
    apps = _ids(bench, target, "applications")
    before = _plan(bench, env, document)
    check(len(apps) == 1 and not before["errors"] and not before["changes"], "The target already had changes")
    uuid = database.split("/")[1]
    check(_ids(bench, source, "redis") == {uuid}, "Redis is missing from the source")

    bench.step = "Move Redis to the project where an application has the same coolify.json key"
    response = bench.http.post(database + "/move", json={"environment_uuid": env})
    moved = response.status_code == 200
    bench.step = "Compare the two environment pages, the target export and its unchanged file plan"
    check(_ids(bench, target, "applications") == apps, "The original application disappeared")
    check(_ids(bench, source, "redis") == (set() if moved else {uuid})
          and _ids(bench, target, "redis") == ({uuid} if moved else set()), "Redis is in the wrong environment")
    check(response.status_code in (200, 409, 422), f"Move returned HTTP {response.status_code}")
    exported = bench.api("GET", f"environments/{env}/config/export")["resources"]
    types = sorted(entry["type"] for entry in exported.values())
    bench.step = f"Move HTTP {response.status_code}, export has {len(types)} resources. Plan without applying"
    after = _plan(bench, env, document)
    removes = any(change["kind"] == "remove" for change in after.get("changes") or [])
    check(types == (["application", "redis"] if moved else ["application"])
          and not after["errors"] and not after["changes"],
          f"Move HTTP {response.status_code}, application in export={'application' in types}, "
          f"Redis in export={'redis' in types}, plan errors={bool(after['errors'])}, removal planned={removes}")


def test_PRSS_78(bench):
    """Handle a move between projects that both use the same coolify.json key for Redis."""
    source, _, database = _paused_cache(bench)
    target, env, _, _ = _linked(bench, "cache", {"type": "redis", "image": REDIS, "name": name()})
    original = {database.split("/")[1]}
    existing = _ids(bench, target, "redis")
    check(len(existing) == 1 and not existing & original, "The target needs its own Redis database")

    bench.step = "Move the database with sync paused to a project with an occupied Redis key"
    response = bench.http.post(database + "/move", json={"environment_uuid": env})
    status = response.status_code
    bench.step = "Check both projects after the move attempt"
    check(_ids(bench, source, "redis") == (set() if status == 200 else original)
          and _ids(bench, target, "redis") == (existing | original if status == 200 else existing),
          f"Move HTTP {status} left a database in the wrong project")
    check(status in (200, 409, 422), f"Move onto an occupied Redis key returned HTTP {status}. "
          "Both databases remain in their original projects")
    _export(bench, env, 2 if status == 200 else 1)


def test_PRSS_79(bench):
    """Clone a database while sync is paused and keep only the original under its coolify.json key."""
    source, env, database = _paused_cache(bench)
    copy = _clone(bench, database)
    bench.step = "Check that the clone is independent of the file that manages the original"
    original, cloned = database.split("/")[1], copy.split("/")[1]
    check(original != cloned and _ids(bench, source, "redis") == {original, cloned},
          "The database clone did not create a separate Redis database")
    exported = _export(bench, env, 2)
    imports = exported["environments"]["production"].get("import") or []
    check(exported["resources"].get("cache", {}).get("name") == bench.api("GET", database)["name"]
          and [item["uuid"] for item in imports] == [cloned],
          "The export did not offer just the new database for adoption")


def _app_and_cache(bench, environment):
    def both():
        data = bench.api("GET", environment)
        apps, caches = data.get("applications"), data.get("redis")
        if not apps or not caches:
            return None
        check(len(apps) == len(caches) == 1, "Expected one application and one Redis in the environment")
        return apps[0]["uuid"], caches[0]["uuid"]

    return wait(both, "the application and Redis in the same environment", 30)


def _redis_peer(row, allowed):
    # Only contact the two databases of this test. No Redis command or password is needed.
    address = next((entry.split("=", 1)[1] for entry in row["Config"]["Env"]
                    if entry.startswith("CACHE_HOST=")), None)
    check(address in allowed, "The application has no host reference to either test database")
    script = (
        "import os, socket\n"
        "try:\n"
        "    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as db:\n"
        "        db.settimeout(2)\n"
        "        db.connect((os.environ['CACHE_HOST'], 6379))\n"
        "        print(db.getpeername()[0])\n"
        "except OSError:\n"
        "    pass"
    )
    return wait(lambda: docker("exec", row["Id"], "python", "-c", script), "a Redis connection from the app", 20)


def test_PRSS_80(bench, page):
    """Connect the copied application to its own Redis when cloning a whole environment in the dashboard."""
    host(bench)
    project, env = _project(bench)
    marker = name()
    app = _application(image={"name": "localhost:5000/testbench", "tag": "1"}, ports={"exposes": "8080"},
                       env={"TEST_MARKER": {"value": marker}, "CACHE_HOST": {"ref": "resource.cache.host"}})
    _apply(bench, _link(bench, project), _document({"cache": {"type": "redis", "image": REDIS}, "web": app}))
    bench.step = "Check which Redis the original application reaches through its file reference"
    source = f"projects/{project}/{env}"
    web, original = _app_and_cache(bench, source)
    source_ip = running(bench, original)["NetworkSettings"]["Networks"]["coolify"]["IPAddress"]
    original_app = _running_app(bench, web)
    verify(bench, web, marker)
    check(_redis_peer(original_app, {original}) == source_ip, "The original did not connect to its own Redis")

    visit(bench, page, f"/project/{project}/environment/{env}/clone")
    bench.step = "Clone both resources to a new environment on localhost without copying data"
    label = name()
    field(page, "New name").fill(label)
    choices = page.locator("button.clone-destinations-table-grid").filter(has_text="localhost")
    shown(choices, "the localhost destination").click()
    settle(page)
    _press(page, "Clone to environment")
    copied = wait(lambda: _find_by_name(bench.api("GET", f"projects/{project}/environments"), label),
                  "the new environment", 30)
    target = f"projects/{project}/{copied['uuid']}"
    cloned_web, cache = _app_and_cache(bench, target)
    check(cache != original and cloned_web != web, "The environment did not receive two independent resources")

    bench.step = "Start the new database and the new application"
    bench.api("POST", f"databases/{cache}/start", 200, {})
    clone_ip = running(bench, cache)["NetworkSettings"]["Networks"]["coolify"]["IPAddress"]
    check(source_ip and clone_ip and clone_ip != source_ip, "Expected distinct Redis addresses")
    cloned_app = redeploy(bench, "applications/" + cloned_web)
    verify(bench, cloned_web, marker)
    bench.step = "Compare the Redis connection from the cloned application with both Docker addresses"
    peer = _redis_peer(cloned_app, {original, cache})
    check(peer != source_ip, "The cloned application connected to the original environment's Redis")
    check(peer == clone_ip, "The cloned application did not connect to the copied Redis")


def test_PRSS_81(bench):
    """Use the new project's value in both the image and the running app after Move and Restart."""
    source, _, route = built_values(bench, ("PRSS_BUILD",))
    app = route.split("/")[1]
    target, env = _project(bench)
    old, new = name(), name()
    shared(bench, "projects/" + source, "REGION", old)
    shared(bench, "projects/" + target, "REGION", new)
    reference = ref("project", "REGION")
    save(bench, route, "PRSS_BUILD", reference, is_buildtime=True, is_runtime=False)
    set_marker(bench, app, reference)
    first = redeploy(bench, route)
    verify(bench, app, old)
    check(read_build(bench, first).get("PRSS_BUILD") == old, "The first build missed the source project value")

    bench.step = "Move the application to a project with a different value under the same key"
    bench.api("POST", route + "/move", 200, {"environment_uuid": env})
    check(_ids(bench, f"projects/{target}/{env}", "applications") == {app}, "The application did not move")
    verify(bench, app, old)
    check(_running_app(bench, app)["Id"] == first["Id"], "The move replaced the running container")

    completed(bench, queue(bench, app, restart=True))
    restarted = _running_app(bench, app, previous=first["Id"])
    verify(bench, app, new)
    built = read_build(bench, restarted).get("PRSS_BUILD")
    if built != new:
        # A fresh deployment controls for the file, the reference and the builder.
        fresh = redeploy(bench, route)
        verify(bench, app, new)
        corrected = read_build(bench, fresh).get("PRSS_BUILD") == new
        check(False, f"Restart served the new value but the build kept the old value={built == old}, "
              f"same image={restarted['Image'] == first['Image']}, full deploy fixed it={corrected}")


def test_PRSS_82(bench, page):
    """Open the logs from Deployments after moving an application while its deployment is queued."""
    host(bench)
    _, app, old_path, marker = create(bench, dockerfile=DOCKERFILE)
    project, env = _project(bench)
    title = bench.api("GET", "projects/" + project)["name"]
    with _one_build(bench) as started:
        _held(bench, started, seconds=20)
        job = _queued(bench, started, app)
        bench.step = "Move the queued application without changing its server"
        moved = bench.api("POST", f"applications/{app}/move", 200, {"environment_uuid": env})
        check(moved["environment_uuid"] == env, "The move did not select the requested environment")
        check(bench.api("GET", "deployments/" + job)["status"] == "queued",
              "The build slot was no longer occupied at the end of the move")
        completed(bench, job)
    verify(bench, app, marker)

    bench.step = "Open the finished deployment directly in the new project"
    log = "/deployment/" + job
    current = f"/project/{project}/environment/{env}/application/{app}" + log
    open_screen(page, current)
    visit(bench, page, "/deployments")
    bench.step = "Follow this job's link from the team deployment list"
    row = shown(page.locator(f'a.dashboard-deployment-table-grid[href$="{log}"]'), "the finished deployment row")
    shows_target = title in row.inner_text()
    path = urlsplit(row.get_attribute("href")).path
    check(path in (old_path + log, current), "Deployments linked to an unexpected page")
    reply = page.goto(path)
    landed = urlsplit(page.url).path
    check(reply and reply.status == 200 and landed == current,
          f"Direct log opens. List shows new project={shows_target}, links to old project={path != current}, "
          f"opens dashboard={landed == '/'}, HTTP {reply.status if reply else 'unavailable'}")
