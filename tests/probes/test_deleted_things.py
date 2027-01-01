"""Compare the selected cleanup options with what remains on the Docker hosts."""

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import queue
from ..running import inspect, running, service
from .test_config_resources import _applied, _document, _named, _send, _status
from .test_copies import _storage
from .test_page_forms import field, shown, visit
from .test_previews import _volume_exists
from .test_running_backups import _file_exists, _host_output
from .test_running_compose import volume_at
from .test_running_databases import REDIS
from .test_second_server import _both_hosts, _inside, _old_file, remote, second_server  # noqa: F401
from .test_status import _app, _containers, _deployment, _location, _uuid
from .test_storage_backups import IDLE


def _delete(bench, route, **choices):
    # Keep the independent Docker cleanup job out of these checks.
    query = "&".join(f"{key}={str(value).lower()}" for key, value in choices.items())
    bench.api("DELETE", route + "?docker_cleanup=false&" + query)
    wait(lambda: bench.http.get(route).status_code == 404, "the resource to leave Coolify", 30)


def _read_marker(volume):
    # Check first because mounting a missing volume can create a new, empty volume.
    if not _volume_exists(volume):
        return None
    return docker("run", "--rm", "--mount", f"type=volume,source={volume},target=/read,readonly",
                  IDLE, "sh", "-ec", "if test -f /read/marker; then cat /read/marker; fi")


def _write_files(container):
    marker = name()
    docker("exec", container, "sh", "-ec",
           'printf %s "$1" > /uploads/marker && cp /uploads/marker /records/marker', "write", marker)
    return marker


# The approval page says "Their data stays unless you select it."
# resources/views/livewire/project/environment-configuration.blade.php:112 and
# resources/js/inertia/pages/Project/EnvironmentConfiguration.svelte:419
# app/Services/ProjectConfig/Adapters/ServiceAdapter.php:577 and app/Models/Service.php:370-375
# backend/internal/projectconfig/apply.go:533-536 and backend/internal/jobs/misc/delete_resource.go:409-416
def test_PRSS_89(bench):
    """Keep uploads when approving a service removal from coolify.json without deleting its data."""
    compose = f"""services:
  web:
    image: {IDLE}
    command: sleep 86400
    init: true
    volumes:
      - ./uploads:/uploads
      - records:/records
volumes:
  records: {{}}
"""
    kept = {"cache": {"type": "redis", "name": name(), "image": REDIS}}
    title = name()
    _, link = _applied(bench, kept | {"site": {"type": "service", "name": title, "compose": compose}})
    route = _named(bench, "services", title)
    web = running(bench, "web-" + _uuid(route))
    root = "/data/coolify/" + route
    config = root + "/docker-compose.yml"
    upload = root + "/uploads/marker"
    volume = volume_at(web, "/records")
    check(volume and _file_exists(config), "The service has no named volume or Compose file")
    check(any(m["Type"] == "bind" and m["Source"] == root + "/uploads" and m["Destination"] == "/uploads"
              for m in web["Mounts"]), "Docker did not mount the relative uploads directory")
    bench.step = "Write user data from the running service to both kinds of storage"
    marker = _write_files(web["Id"])
    check(_host_output("cat", upload) == marker.encode() and _read_marker(volume) == marker,
          "The service did not save both files")

    revision = _send(bench, link, _document(kept))
    bench.step = "Approve only the removal of the service with Also delete its data unchecked"
    check(_status(bench, link, revision) == "waiting_approval", "Coolify did not ask for removal approval")
    bench.api("POST", f"config/revisions/{revision}/approve", 200, {"delete_data": []})
    wait(lambda: bench.http.get(route).status_code == 404, "the approved service removal", 75)
    wait(lambda: not inspect(web["Id"]) and not _file_exists(config), "the container and Compose file to go", 75)
    bench.step = "Compare the uploaded file and the named volume after configuration cleanup"
    named = _read_marker(volume) == marker
    uploaded = _file_exists(upload) and _host_output("cat", upload) == marker.encode()
    check(named and uploaded, f"Configuration removed. Named volume data kept={named}, uploaded file kept={uploaded}")


# app/Actions/Application/StopApplication.php:25-30 and app/Models/Application.php:763-775
# backend/internal/jobs/misc/delete_resource.go:120-132,262-278
def test_PRSS_90(bench, remote):
    """Remove generated configuration files from both servers when deleting an application."""
    app = _app(bench, _location(bench))
    marker = name()
    bench.api("POST", app + "/envs", 201,
              dict(key="PRSS_VALUE", value=marker, is_runtime=True, is_buildtime=False))
    _, _, primary, other = _both_hosts(bench, remote, app)
    bench.step = "Check that both copies use the test variable and have a generated environment file"
    path = "/data/coolify/" + app + "/.env"
    for engine, container in ((docker, primary), (_inside, other)):
        check(engine("exec", container, "sh", "-c", 'printf %s "$PRSS_VALUE"') == marker,
              "The variable did not reach both deployments")
    check(_file_exists(path) and _old_file(path), "One deployment has no generated environment file")

    bench.step = "Delete the whole application with both destinations still attached"
    _delete(bench, app, delete_configurations=True)
    wait(lambda: not inspect(primary) and not _inside("ps", "-aq", "--filter", "id=" + other),
         "both application containers to be removed", 90)
    bench.step = "Check the generated files on the primary and additional servers after both containers are gone"
    try:
        wait(lambda: not _file_exists(path) and not _old_file(path), "both configuration files to go", 30)
    except CheckFailed:
        raise CheckFailed(f"Both containers are gone. Generated .env remains on primary={_file_exists(path)}, "
                          f"additional server={_old_file(path)}") from None


def _network_exists(network_id):
    return network_id in docker("network", "ls", "--no-trunc", "--filter", "id=" + network_id,
                                "--format", "{{.ID}}").splitlines()


# app/Actions/Service/DeleteService.php:25-31 and app/Models/Service.php:379-383
# backend/internal/jobs/misc/delete_resource.go:404-416 and backend/internal/stopping/stopping.go:337-345
def test_PRSS_91(bench):
    """Remove the private network created by Compose as well as the service network on deletion."""
    route, [web] = service(bench, f"""services:
  web:
    image: {IDLE}
    command: sleep 86400
    init: true
    networks: [backend]
networks:
  backend:
    internal: true
""", "web")
    bench.step = "Identify the service network and its private Compose network by Docker ID"
    uuid = _uuid(route)
    networks = web["NetworkSettings"]["Networks"]
    check(uuid in networks, "The service has no default Coolify network")
    main = networks[uuid]["NetworkID"]
    label = '{{index .Labels "com.docker.compose.project"}}/{{index .Labels "com.docker.compose.network"}}'
    private = [n["NetworkID"] for key, n in networks.items() if key != uuid
               and docker("network", "inspect", "-f", label, n["NetworkID"]) == uuid + "/backend"]
    check(len(private) == 1 and _network_exists(main) and _network_exists(private[0]),
          "Docker did not create both networks for this service")
    config = "/data/coolify/" + route + "/docker-compose.yml"
    check(_file_exists(config), "The service has no generated Compose file")

    bench.step = "Delete the service with non-predefined network removal selected"
    _delete(bench, route, delete_connected_networks=True, delete_configurations=True)
    # Both implementations remove the configuration after network cleanup.
    wait(lambda: not inspect(web["Id"]) and not _file_exists(config), "service cleanup to finish", 75)
    check(not _network_exists(main), "The default service network remains")
    check(not _network_exists(private[0]), "The service and its default network are gone. The private network remains")


# app/Actions/Application/StopApplication.php:52-57 and app/Models/Application.php:781-793
# backend/internal/stopping/application.go:171-176 and backend/internal/jobs/misc/delete_resource.go:324-341
def test_PRSS_92(bench):
    """Remove the volume declared in a Dockerfile when deleting the application and all its volumes."""
    dockerfile = f"""FROM {IDLE}
VOLUME ["/uploads"]
CMD ["python", "-m", "http.server", "80"]
"""
    route = _app(bench, _location(bench), dockerfile=dockerfile)
    _storage(bench, route, "/records")
    _deployment(bench, route)
    [container] = _containers(bench, route)
    web = running(bench, container)
    uploads = volume_at(web, "/uploads")
    records = volume_at(web, "/records")
    check(uploads and records and uploads != records, "Expected two different Docker volumes")
    bench.step = "Write to the Dockerfile volume and the volume added in Coolify"
    marker = _write_files(container)
    check(_read_marker(uploads) == _read_marker(records) == marker, "The two volumes did not receive the data")

    bench.step = "Delete the application and all its volumes"
    _delete(bench, route, delete_volumes=True, delete_configurations=True)
    wait(lambda: not inspect(container) and not _volume_exists(records), "the container and named volume to go", 75)
    bench.step = "Check whether the Dockerfile volume still contains the uploaded file"
    try:
        wait(lambda: not _volume_exists(uploads), "the Dockerfile volume to go", 20)
    except CheckFailed:
        raise CheckFailed("The named volume is gone. The Dockerfile volume remains. "
                          f"Original file readable={_read_marker(uploads) == marker}") from None


def _existing_volume(bench, page, where, app, volume):
    base = f"/project/{where['project_uuid']}/environment/{where['environment_uuid']}"
    visit(bench, page, base + "/application/" + _uuid(app) + "/persistent-storage")
    bench.step = "Choose the database volume in the application's existing volume list"
    shown(page.get_by_role("button", name="Add mount", exact=True).filter(visible=True), "Add mount").click()
    shown(page.get_by_role("menuitem", name="Volume mount", exact=True).filter(visible=True), "Volume mount").click()
    shown(page.locator("#existing_volume-trigger"), "the existing volume selector").click()
    shown(page.get_by_role("option", name=volume, exact=True), "the database volume").click()
    dialog = page.get_by_role("dialog", name="Add volume mount")
    field(page, "Destination Path", dialog).fill("/records")
    shown(dialog.get_by_role("button", name="Add volume", exact=True), "Add volume").click()

    def saved():
        rows = bench.api("GET", app + "/storages")["persistent_storages"]
        return any(r["name"] == volume and r["mount_path"] == "/records" and r.get("is_external") for r in rows)

    wait(saved, "the external volume in the application settings", 20)
    return saved


# app/Livewire/Project/Service/Storage.php:359-371, app/Models/StandaloneSqlite.php:367-406
# app/Http/Controllers/Api/DatabasesController.php:3163 and app/Livewire/Project/Shared/Danger.php:106
# backend/handlers/web/volumes/actions.go:226-238, backend/internal/databases/connected.go:43-82
def test_PRSS_93(bench, page):
    """Protect SQLite data used by a stopped app that selected the existing volume in the dashboard."""
    where = _location(bench)
    data = where | dict(image="peakimages/sqlite:3.55.0-v0.4.0", sqlite_databases="app.db")
    uuid = bench.api("POST", "databases/sqlite", 201, data)["uuid"]
    database = "databases/" + uuid
    bench.api("POST", database + "/start", 200, {})
    volume = volume_at(running(bench, uuid), "/var/lib/sqlite")
    check(volume, "The SQLite container has no data volume")
    marker = name()
    bench.step = "Store a row in the SQLite database"
    wait(lambda: bench.api("GET", database)["status"].startswith("running"), "the running SQLite database", 60)
    docker("exec", uuid, "sqlite3", "/var/lib/sqlite/app.db",
           f"CREATE TABLE fixture (value TEXT); INSERT INTO fixture VALUES ('{marker}');")

    app = _app(bench, where | {"name": name()},
               dockerfile=f'FROM {IDLE}\nCMD ["python", "-m", "http.server", "80"]\n')
    mounted = _existing_volume(bench, page, where, app, volume)
    _deployment(bench, app)
    [container] = _containers(bench, app)
    bench.step = "Read the SQLite row from the application and stop only the application"
    read = ("import sqlite3; db = sqlite3.connect('file:/records/app.db?mode=ro', uri=True); "
            "print(db.execute('SELECT value FROM fixture').fetchone()[0])")
    check(docker("exec", container, "python", "-c", read) == marker, "The app did not read the SQLite row")
    bench.api("POST", app + "/stop", 200, {"docker_cleanup": False})
    wait(lambda: not inspect(container) and bench.api("GET", app)["status"].startswith("exited"),
         "the stopped app to release the Docker volume", 60)
    check(mounted() and _volume_exists(volume), "The stopped app lost the saved mount before deletion")

    bench.step = "Delete SQLite while the stopped application still has the mount"
    response = bench.http.delete(database + "?delete_volumes=true&docker_cleanup=false")
    if response.status_code in (409, 422):
        check(_volume_exists(volume) and bench.http.get(database).status_code == 200,
              "The refused deletion still removed the database or its volume")
        return
    check(response.status_code == 200, f"Unexpected database delete HTTP {response.status_code}")
    wait(lambda: not inspect(uuid) and bench.http.get(database).status_code == 404, "SQLite deletion", 75)
    try:
        wait(lambda: not _volume_exists(volume), "the result of volume removal", 20)
    except CheckFailed:
        raise CheckFailed("HTTP 200. Coolify deleted the mounted database but its Docker volume remains") from None
    linked = mounted()
    deployment = queue(bench, _uuid(app))
    bench.step = "Redeploy the unchanged application after the database volume disappeared"

    def finished():
        state = bench.api("GET", "deployments/" + deployment)["status"]
        return state if state not in ("queued", "in_progress") else None

    result = wait(finished, "the application deployment result", 90)
    raise CheckFailed(f"HTTP 200. SQLite volume deleted. Mount still configured={linked}, next deployment={result}")
