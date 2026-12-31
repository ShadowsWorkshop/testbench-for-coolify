import secrets
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import containers, create, queue
from ..running import IMAGE, database, host, inspect, running, serves, service

REGISTRY = "localhost:18500"
REDIS = "redis:7.4.7-alpine"


def _server(bench):
    return "servers/" + host(bench)


def _proxy(bench):
    route = _server(bench) + "/proxy"
    if (row := inspect("coolify-proxy")) and row["State"]["Running"]:
        return
    bench.step = "Start the server proxy through the API"
    proxy = bench.api("GET", route)
    if (proxy.get("proxy_type") or "").upper() in ("", "NONE"):
        bench.api("PATCH", route, 200, {"proxy_type": "TRAEFIK"})
    else:
        bench.api("POST", route + "/restart", 200, {})
    running(bench, "coolify-proxy")


def _hostname():
    return name() + ".127.0.0.1.sslip.io"


def _request(hostname, path="/", *, port=80, auth=None, encoding="identity"):
    try:
        return httpx.get(f"http://127.0.0.1:{port}{path}", auth=auth, timeout=3,
                         headers={"Host": hostname, "Accept-Encoding": encoding},
                         trust_env=False, follow_redirects=False)
    except httpx.TransportError:
        return None


def _body(hostname, expected, path="/", *, auth=None, encoding="identity"):
    def probe():
        reply = _request(hostname, path, auth=auth, encoding=encoding)
        expected_encoding = "gzip" if encoding == "gzip" else None
        return (reply is not None and reply.status_code == 200 and reply.text == expected
                and reply.headers.get("content-encoding") == expected_encoding)

    wait(probe, "the expected marker and encoding through the proxy", 45)


def _status(hostname, status, path="/", header=None, port=80):
    def probe():
        reply = _request(hostname, path, port=port)
        return reply is not None and reply.status_code == status and (header is None or header in reply.headers)

    wait(probe, f"HTTP {status} through the local port", 45)


def _fixture(bench, **fields):
    host(bench)
    _, app, _, marker = create(bench)
    route = "applications/" + app
    bench.step = "Save the fixture application settings"
    bench.api("PATCH", route, 200, {"is_force_https_enabled": False} | fields)
    return route, marker


def _deploy(bench, route):
    app = route.split("/")[1]
    deployment = queue(bench, app)
    bench.step = "Wait for the fixture deployment to finish"

    def finished():
        row = bench.api("GET", "deployments/" + deployment)
        if row["status"] in ("queued", "in_progress"):
            return False
        check(row["status"] == "finished", "The fixture deployment did not finish successfully")
        return True

    wait(finished, "a successful fixture deployment", 150)
    bench.step = "Find the running fixture container"
    ids = wait(lambda: ids if len(ids := containers(app)) == 1 else None, "one fixture container", 45)
    return running(bench, ids[0])


def test_PRUP_01(bench):
    """Send requests for two hostnames to their own applications."""
    _proxy(bench)
    first, second = _hostname(), _hostname()
    first_route, first_marker = _fixture(bench, domains=f"http://{first}")
    second_route, second_marker = _fixture(bench, domains=f"http://{second}")
    _deploy(bench, first_route)
    _deploy(bench, second_route)

    bench.step = "Check both hostnames after both deployments"
    _body(first, first_marker)
    _body(second, second_marker)


def test_PRUP_02(bench):
    """Strip a configured domain path and keep the application off the host root."""
    _proxy(bench)
    hostname = _hostname()
    route, marker = _fixture(bench, domains=f"http://{hostname}/upkeep",
                             is_stripprefix_enabled=True)
    _deploy(bench, route)

    bench.step = "Read the upstream file through the configured path"
    _body(hostname, marker, "/upkeep/index.html")
    bench.step = "Check that a request outside the configured path has no route"
    _status(hostname, 404, "/index.html")

    bench.step = "Turn prefix stripping off and redeploy"
    bench.api("PATCH", route, 200, {"is_stripprefix_enabled": False})
    container = _deploy(bench, route)["Id"]
    bench.step = "Read a different file selected by the full upstream path"
    full_path_marker = name()
    docker("exec", container, "sh", "-ec",
           'mkdir -p /tmp/upkeep; printf "%s" "$1" > /tmp/upkeep/index.html', "sh", full_path_marker)
    _body(hostname, full_path_marker, "/upkeep/index.html")


def test_PRUP_03(bench):
    """Use the domain port for the upstream while serving HTTP on the proxy port."""
    _proxy(bench)
    hostname = _hostname()
    route, marker = _fixture(bench, domains=f"http://{hostname}:8080",
                             ports_exposes="8081", health_check_enabled=False)
    _deploy(bench, route)

    bench.step = "Read the application on port 80 with a portless Host header"
    _body(hostname, marker)


def test_PRUP_04(bench):
    """Redirect the bare hostname to its www hostname and preserve the request path."""
    _proxy(bench)
    hostname = _hostname()
    www = "www." + hostname
    route, marker = _fixture(bench, domains=f"http://{hostname},http://{www}", redirect="www")
    _deploy(bench, route)

    bench.step = "Check the www destination and the redirect to it"
    _body(www, marker, "/index.html")

    def redirected():
        reply = _request(hostname, "/index.html?source=probe")
        if reply is None or reply.status_code not in (301, 302, 307, 308):
            return False
        target = urlsplit(reply.headers.get("location", ""))
        return (target.scheme, target.netloc, target.path, target.query) == (
            "http", www, "/index.html", "source=probe")

    wait(redirected, "a redirect to the www hostname with the same path and query", 45)


def test_PRUP_05(bench):
    """Compress a large response when the request accepts gzip."""
    _proxy(bench)
    hostname = _hostname()
    route, marker = _fixture(bench, domains=f"http://{hostname}", is_gzip_enabled=True)
    container = _deploy(bench, route)["Id"]
    bench.step = "Write a response above the proxy compression threshold"
    docker("exec", container, "python", "-c",
           "from pathlib import Path; import sys; Path('/tmp/large.html').write_text(sys.argv[1] * 256)",
           marker)

    bench.step = "Compare identity and gzip responses for the same file"
    _body(hostname, marker * 256, "/large.html")
    _body(hostname, marker * 256, "/large.html", encoding="gzip")


def test_PRUP_06(bench):
    """Serve the application with valid basic credentials and turn the challenge off again."""
    _proxy(bench)
    hostname = _hostname()
    route, marker = _fixture(bench, domains=f"http://{hostname}")
    password = secrets.token_urlsafe(24)
    bench.step = "Enable HTTP basic authentication"
    bench.api("PATCH", route, 200, {"is_http_basic_auth_enabled": True,
                                    "http_basic_auth_username": "upkeep",
                                    "http_basic_auth_password": password})
    _deploy(bench, route)

    bench.step = "Check the authentication challenge and sign in"
    _status(hostname, 401, header="www-authenticate")
    _body(hostname, marker, auth=("upkeep", password))
    bench.step = "Disable HTTP basic authentication and redeploy"
    bench.api("PATCH", route, 200, {"is_http_basic_auth_enabled": False})
    _deploy(bench, route)
    bench.step = "Verify access without credentials after disabling authentication"
    _body(hostname, marker)


def test_PRUP_07(bench):
    """Withdraw the old proxy route after replacing and then clearing an application domain."""
    _proxy(bench)
    old, new = _hostname(), _hostname()
    route, marker = _fixture(bench, domains=f"http://{old}", ports_mappings="18501:8080")
    _deploy(bench, route)
    bench.step = "Verify the original route before replacing it"
    _body(old, marker)

    bench.step = "Replace the domain and redeploy"
    bench.api("PATCH", route, 200, {"domains": f"http://{new}"})
    _deploy(bench, route)
    bench.step = "Check the replacement route and require the original route to stop"
    _body(new, marker)
    _status(old, 404)

    bench.step = "Clear the domain and redeploy"
    bench.api("PATCH", route, 200, {"domains": None})
    _deploy(bench, route)
    serves(bench, 18501, marker)
    bench.step = "Check that the proxy withdrew the last domain of the running application"
    _status(new, 404)
    _status(old, 404)


def _registry_row(bench, route):
    rows = bench.api("GET", route)
    check(not rows.get("error"), "The registry logins could not be read")
    return next((row for row in rows["registries"] if row["registry"] == REGISTRY), None)


def _seed_registry(folder, container, username, password, image):
    # The seed login lives in a separate Docker config from the server login.
    try:
        entry = docker("run", "--rm", "httpd:2.4.66-alpine", "htpasswd", "-nbB", username, password)
        auth_file = folder / "htpasswd"
        auth_file.write_text(entry + "\n")
        docker("run", "-d", "--name", container, "-p", "127.0.0.1:18500:5000",
               "-v", f"{auth_file}:/auth/htpasswd:ro", "-e", "REGISTRY_AUTH=htpasswd",
               "-e", "REGISTRY_AUTH_HTPASSWD_REALM=Testbench",
               "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd", "registry:2.8.3")
        _status(REGISTRY, 401, "/v2/", header="www-authenticate", port=18500)
        config = folder / "docker"
        config.mkdir()
        subprocess.run(["docker", "--config", str(config), "login", REGISTRY,
                        "--username", username, "--password-stdin"],
                       input=password + "\n", text=True, timeout=30, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        docker("tag", IMAGE, image)
        docker("--config", str(config), "push", image)
        docker("image", "rm", image)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("Could not seed the password-protected registry") from None


def test_PRUP_08(bench):
    """Use a saved server registry login to pull an uncached image and remove the login on logout."""
    route = _server(bench) + "/registries"
    entry = route + "/" + REGISTRY
    container = "prup-registry-" + name()
    username, password = "upkeep", secrets.token_urlsafe(24)
    repository = REGISTRY + "/" + name()
    image = repository + ":1"
    with TemporaryDirectory() as folder:
        bench.step = "Seed a password-protected registry and remove the local image tag"
        try:
            _seed_registry(Path(folder), container, username, password, image)
            check(not _exists("image", image), "The private image tag is already cached")
            before = _registry_row(bench, route)
            check(before is None or not before["logged_in"], "The server already has a registry login")

            bench.step = "Save and verify the server registry login"
            bench.api("POST", route, 200, {"registry": REGISTRY, "username": username,
                                           "password": password})
            try:
                bench.api("POST", entry + "/check", 200, {})
                saved = _registry_row(bench, route)
                check(saved and saved["logged_in"] and saved["username"] == username,
                      "The server registry login was not listed")
                app, marker = _fixture(bench, docker_registry_image_name=repository,
                                       docker_registry_image_tag="1", ports_mappings="18502:8080")
                _deploy(bench, app)
                serves(bench, 18502, marker)
            finally:
                bench.step = "Log out of the server registry"
                bench.api("DELETE", entry)

            bench.step = "Check that the server registry login is gone"
            after = _registry_row(bench, route)
            check(after is None or not after["logged_in"], "The server still lists a registry login")
            bench.api("POST", entry + "/check", 400, {})
        finally:
            if inspect(container) is not None:
                docker("rm", "-f", container)


def _exists(kind, item):
    if kind == "image":
        return bool(docker("image", "ls", "-q", item))
    return item in docker(kind, "ls", "--format", "{{.Name}}").splitlines()


def _cleanup(bench, route, **options):
    bench.step = "Protect the fixture image and record previous cleanup executions"
    if inspect("prup-fixture-image-guard") is None:
        docker("run", "-d", "--name", "prup-fixture-image-guard", "-e", "TEST_MARKER=guard", IMAGE)
    executions = route + "/executions"
    previous = {row["uuid"] for row in bench.api("GET", executions)}
    bench.step = "Run a manual cleanup and wait for a new terminal record"
    bench.api("POST", route + "/run", 200, options)

    def finished():
        for row in bench.api("GET", executions):
            if row["uuid"] not in previous and row["status"] in ("success", "failed") and row["finished_at"]:
                return row
        return None

    record = wait(finished, "a new finished Docker cleanup execution", 150)
    check(record["status"] == "success", "The cleanup execution reported failure")
    check(record.get("created_at") and record.get("message"), "The cleanup record is incomplete")


def test_PRUP_09(bench):
    """Use saved cleanup options and honor one-run overrides without saving them."""
    route = _server(bench) + "/docker-cleanup"
    fields = {"delete_unused_volumes": False, "delete_unused_networks": True}
    bench.step = "Read settings and create an unused volume and network"
    original = bench.api("GET", route)
    volume, network = "prup-volume-" + name(), "prup-network-" + name()
    docker("volume", "create", volume)
    docker("network", "create", network)
    try:
        bench.step = "Save opposite settings for unused volumes and networks"
        bench.api("PATCH", route, 200, fields)
        saved = bench.api("GET", route)
        check(all(saved[key] is value for key, value in fields.items()), "The cleanup options were not saved")

        _cleanup(bench, route)
        bench.step = "Compare the successful execution with the saved options"
        check(_exists("volume", volume), "Cleanup removed an unused volume with volume cleanup off")
        check(not _exists("network", network), "Cleanup left an unused network with network cleanup on")

        docker("network", "create", network)
        _cleanup(bench, route, delete_unused_volumes=True, delete_unused_networks=False)
        bench.step = "Compare the successful execution with the one-run overrides"
        check(not _exists("volume", volume), "Cleanup left an unused named volume with volume cleanup on")
        check(_exists("network", network), "Cleanup removed an unused network with network cleanup off")
        saved = bench.api("GET", route)
        check(all(saved[key] is value for key, value in fields.items()), "The one-run options changed the settings")
    finally:
        bench.step = "Restore the original cleanup settings"
        bench.api("PATCH", route, 200, {key: original[key] for key in fields})
        for kind, item in (("volume", volume), ("network", network)):
            if _exists(kind, item):
                docker(kind, "rm", item)


def test_PRUP_10(bench):
    """Preserve stopped resources and a rollback image while pruning unused Docker objects."""
    cleanup = _server(bench) + "/docker-cleanup"
    repository = "localhost:5000/prup-" + name()
    current, rollback = repository + ":2", repository + ":1"
    bench.step = "Publish the current application image to the fixture registry"
    docker("tag", IMAGE, current)
    docker("push", current)
    app, _ = _fixture(bench, docker_registry_image_name=repository, docker_registry_image_tag="2",
                      docker_images_to_keep=1)
    bench.step = "Add persistent storage to the application"
    bench.api("POST", app + "/storages", 201,
              {"type": "persistent", "name": "prup-app-" + name(), "mount_path": "/probe"})
    app_container = _deploy(bench, app)
    bench.step = "Create a distinct rollback image of the application"
    docker("commit", "--change", "ENV FIXTURE_PREFIX=rollback-", app_container["Id"], rollback)
    _, db_container = database(bench, "redis", REDIS)
    _, (service_container,) = service(bench, f"""services:
  web:
    image: {IMAGE}
    environment:
      TEST_MARKER: upkeep
    volumes:
      - data:/probe
volumes:
  data:
""", "web")

    bench.step = "Write to the volumes and stop the containers without deleting them"
    protected = []
    for row, mount, kind in ((app_container, "/probe", "application"),
                             (db_container, "/data", "database"),
                             (service_container, "/probe", "service")):
        container = row["Id"]
        volume = next((item["Name"] for item in row["Mounts"]
                       if item["Type"] == "volume" and item["Destination"] == mount), None)
        check(volume, f"The {kind} does not have its expected named volume")
        network = "prup-" + kind + "-" + name()
        docker("network", "create", network)
        docker("network", "connect", network, container)
        marker = name()
        docker("exec", container, "sh", "-ec", 'printf "%s" "$1" > "$2/prup-marker"', "sh", marker, mount)
        docker("stop", container)
        protected.append((kind, container, volume, network, mount, marker))

    bench.step = "Create unused containers, a volume and a network as controls"
    external, disposable = "prup-external-" + name(), "prup-disposable-" + name()
    docker("create", "--name", external, IMAGE)
    docker("create", "--name", disposable, "--label", "coolify.managed=true", IMAGE)
    unused_volume, unused_network = "prup-unused-" + name(), "prup-unused-" + name()
    docker("volume", "create", unused_volume)
    docker("network", "create", unused_network)
    original = bench.api("GET", cleanup)
    bench.api("PATCH", cleanup, 200, {"disable_application_image_retention": False})
    try:
        _cleanup(bench, cleanup, delete_unused_volumes=True, delete_unused_networks=True)
        bench.step = "Compare the successful execution with actual removals"
        check(inspect(disposable) is None, "The unused managed container survived cleanup")
        check(not _exists("volume", unused_volume), "The unused named volume survived cleanup")
        check(not _exists("network", unused_network), "The unused network survived cleanup")
        check(inspect(external) is not None, "Cleanup removed a container Coolify did not create")
        check(_exists("image", rollback), "Cleanup removed the retained rollback image")

        for kind, container, volume, network, mount, marker in protected:
            bench.step = f"Restart the stopped {kind} and check its data and network"
            row = inspect(container)
            check(row and not row["State"]["Running"], f"Cleanup changed the stopped {kind} container")
            check(_exists("volume", volume), f"Cleanup removed the {kind} volume")
            check(_exists("network", network), f"Cleanup removed the {kind} network")
            docker("start", container)
            row = running(bench, container)
            check(network in row["NetworkSettings"]["Networks"], f"The {kind} lost its network")
            check(docker("exec", container, "cat", mount + "/prup-marker") == marker,
                  f"The {kind} lost the data in its named volume")
    finally:
        bench.step = "Restore the original rollback image retention setting"
        bench.api("PATCH", cleanup, 200,
                  {"disable_application_image_retention": original["disable_application_image_retention"]})


def test_PRUP_11(bench):
    """Keep another application's rollback image when the repository names share a prefix."""
    cleanup = _server(bench) + "/docker-cleanup"
    first = "localhost:5000/prup-" + name()
    second = first + "-web"
    _fixture(bench, docker_registry_image_name=first, docker_images_to_keep=0)
    _fixture(bench, docker_registry_image_name=second, docker_images_to_keep=1)

    bench.step = "Tag the unused images of both applications"
    first_image, second_image = first + ":1", second + ":1"
    docker("tag", IMAGE, first_image)
    docker("tag", IMAGE, second_image)
    original = bench.api("GET", cleanup)
    bench.api("PATCH", cleanup, 200, {"disable_application_image_retention": False})
    try:
        _cleanup(bench, cleanup, delete_unused_volumes=False, delete_unused_networks=False)
        bench.step = "Compare each application's retained images with its own setting"
        check(not _exists("image", first_image), "Cleanup kept the first image with retention set to zero")
        check(_exists("image", second_image), "Cleanup removed the second application's retained image")
    finally:
        bench.step = "Restore the original rollback image retention setting"
        bench.api("PATCH", cleanup, 200,
                  {"disable_application_image_retention": original["disable_application_image_retention"]})
