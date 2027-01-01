"""Verify ordinary punctuation through generated configuration and live resources."""
from subprocess import CalledProcessError, TimeoutExpired
from urllib.parse import unquote, urlsplit

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import DOCKERFILE, containers, create, encoded, queue
from ..running import database, host, inspect, proxy
from ..workloads import healthy
from .test_builds import from_repo, repository, response, save
from .test_maintenance import _hostname, _reply

POSTGRES = "postgres:15.15-alpine"
MYSQL = "mysql:8.4.7"
PASSWORD = "Blue@2027:notes#50%/ready"


def _app(bench, dockerfile=DOCKERFILE, **settings):
    host(bench)
    _, app, _, marker = create(bench, dockerfile=dockerfile)
    route = f"applications/{app}"
    bench.api("PATCH", route, 200, settings)
    return route, marker


def _deploy(bench, route):
    uuid = route.split("/")[1]
    deployment = queue(bench, uuid)
    bench.step = "Check that the configured fixture deploys"

    def finished():
        state = bench.api("GET", f"deployments/{deployment}")["status"]
        if state in ("queued", "pending", "in_progress"):
            return False
        check(state == "finished", "The deployment did not finish")
        return True

    wait(finished, "a completed deployment", 70)
    ids = containers(uuid)
    check(len(ids) == 1, "Expected one running fixture container")
    return inspect(ids[0])


def _exec(container, *args):
    try:
        return docker("exec", container, *args)
    except (CalledProcessError, TimeoutExpired):
        raise CheckFailed("The fixture container command failed") from None


def _health(path="/", **settings):
    return {"health_check_enabled": True, "health_check_type": "http", "health_check_host": "127.0.0.1",
            "health_check_method": "GET", "health_check_port": 8080, "health_check_path": path,
            "health_check_interval": 1, "health_check_timeout": 3, "health_check_retries": 8} | settings


def _runtime_var(bench, route, key, value, *, method="POST"):
    bench.api(method, route + "/envs", 201, {"key": key, "value": value, "is_literal": True,
                                            "is_multiline": False, "is_runtime": True, "is_buildtime": False})


def _connection(bench, engine, image, scheme, **fields):
    route, container = database(bench, engine, image, **fields)
    healthy(container["Id"])
    bench.step = "Read the generated internal database URL"
    value = bench.api("GET", route).get("internal_db_url")
    check(isinstance(value, str) and value, "The API did not return an internal database URL")
    try:
        parsed = urlsplit(value)
        check(parsed.scheme == scheme and parsed.hostname and parsed.port, "The connection URL split incorrectly")
    except ValueError:
        raise CheckFailed("The connection URL has an invalid authority") from None
    check(unquote(parsed.username or "") == "bench_user", "The generated URL changed the database user")
    check(unquote(parsed.password or "") == PASSWORD, "The generated URL changed the database password")
    check(unquote(parsed.path) == "/bench_syntax", "The generated URL changed the database name")
    return container["Id"], value, parsed


def test_PRPF_38(bench):
    """Run a health check on a path with an encoded space and a semicolon."""
    path = "/health%20ready;v1"
    fixture = DOCKERFILE + "\nRUN python -c \"from pathlib import Path; Path('/tmp/health ready;v1').write_text('ready')\"\n"
    route, _ = _app(bench, fixture, **_health(path))
    row = _deploy(bench, route)
    bench.step = "Check the path in the running Docker health command"
    command = (row["Config"].get("Healthcheck") or {}).get("Test", [])
    check(len(command) == 2 and path in command[1], "The health check did not keep its saved path")
    healthy(row["Id"])


def test_PRPF_39(bench):
    """Match literal quotes, a dollar sign and a hash in an HTTP health check body."""
    marker = 'What\'s "new" for $plan #2'
    route, _ = _app(bench, **_health(health_check_response_text=marker))
    _runtime_var(bench, route, "TEST_MARKER", marker, method="PATCH")
    row = _deploy(bench, route)
    bench.step = "Check that Docker accepts the response text"
    command = (row["Config"].get("Healthcheck") or {}).get("Test", [])
    check(len(command) == 2 and "grep -qF" in command[1], "The health command did not check the response text")
    healthy(row["Id"])
    check(dict(item.partition("=")[::2] for item in row["Config"]["Env"]).get("TEST_MARKER") == marker,
          "The fixture lost the literal response text")


def test_PRPF_40(bench):
    """Connect to PostgreSQL using its generated URL for a password with URL punctuation."""
    container, value, _ = _connection(bench, "postgresql", POSTGRES, "postgres",
                                      postgres_db="bench_syntax", postgres_user="bench_user",
                                      postgres_password=PASSWORD)
    bench.step = "Use the generated PostgreSQL URL with psql"
    check(_exec(container, "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-d", value, "-c", "SELECT 1") == "1",
          "The generated PostgreSQL URL did not authenticate")


def test_PRPF_41(bench):
    """Connect to MySQL with the credentials decoded from its generated URL."""
    container, _, parsed = _connection(bench, "mysql", MYSQL, "mysql",
                                       mysql_database="bench_syntax", mysql_user="bench_user",
                                       mysql_password=PASSWORD)
    bench.step = "Use the decoded MySQL URL with the client"
    check(_exec(container, "mysql", "--protocol=TCP", "-h", parsed.hostname, "-P", str(parsed.port),
                "-u", unquote(parsed.username), "--password=" + unquote(parsed.password),
                "bench_syntax", "-Nse", "SELECT 1") == "1", "The MySQL URL credentials did not authenticate")


def test_PRPF_42(bench):
    """Keep distinct Docker volumes whose names differ by a dot and a hyphen."""
    route, _ = _app(bench, health_check_enabled=False)
    mounts = {"/bench/dot": "release.v2", "/bench/dash": "release-v2"}
    for path, label in mounts.items():
        bench.api("POST", route + "/storages", 201, {"type": "persistent", "name": label, "mount_path": path})
    row = _deploy(bench, route)
    bench.step = "Compare both mounted Docker volume names"
    actual = {item["Destination"]: item.get("Name") for item in row["Mounts"] if item.get("Type") == "volume"}
    for path, suffix in mounts.items():
        check((actual.get(path) or "").endswith(suffix), "The mounted volume did not keep its name")
    check(actual["/bench/dot"] != actual["/bench/dash"], "The two mounts point to the same volume")


def test_PRPF_43(bench):
    """Keep an IPv6 address in a saved Docker extra-host option."""
    route, _ = _app(bench, health_check_enabled=False,
                    custom_docker_run_options="--add-host 'bench-ipv6=[2001:db8::5]'")
    row = _deploy(bench, route)
    bench.step = "Read the extra host from Docker inspect"
    values = row["HostConfig"].get("ExtraHosts") or []
    check(any(item.replace("[", "").replace("]", "").replace("=", ":", 1) == "bench-ipv6:2001:db8::5"
              for item in values), "The Docker extra-host option changed its IPv6 address")


def test_PRPF_44(bench):
    """Keep a directory with a space as one custom Docker entrypoint argument."""
    fixture = '''FROM python:3.12.11-alpine3.22
EXPOSE 8080
RUN mkdir -p "/tmp/release notes"
CMD []
'''
    route, _ = _app(bench, fixture, health_check_enabled=False,
                    custom_docker_run_options="""--entrypoint 'python -m http.server 8080 --directory "/tmp/release notes"'""")
    row = _deploy(bench, route)
    bench.step = "Read the entrypoint arguments from Docker inspect"
    check(row["Config"]["Entrypoint"] == ["python", "-m", "http.server", "8080", "--directory", "/tmp/release notes"],
          "The entrypoint split the directory argument")


def test_PRPF_45(bench):
    """Keep a final backslash and a leading hash in adjacent runtime variables."""
    route, _ = _app(bench, health_check_enabled=False)
    expected = {"BENCH_PATH": "C:\\release\\", "BENCH_NOTE": '# "price" $25'}
    for key, value in expected.items():
        _runtime_var(bench, route, key, value)
    row = _deploy(bench, route)
    bench.step = "Compare both literal values in the running container"
    actual = dict(item.partition("=")[::2] for item in row["Config"]["Env"])
    check(all(actual.get(key) == value for key, value in expected.items()),
          "The neighboring runtime values did not survive dotenv rendering")


def test_PRPF_46(bench):
    """Route a domain path containing an encoded space through the proxy."""
    proxy(bench)
    hostname = _hostname()
    path = "/release%20notes"
    route, marker = _app(bench, domains=f"http://{hostname}{path}",
                         is_stripprefix_enabled=True, health_check_enabled=False)
    _deploy(bench, route)
    bench.step = "Request the path with the saved URL encoding"
    _reply(hostname, path + "/index.html", 200, marker)


def test_PRPF_47(bench):
    """Preserve an Nginx variable and a quoted hash in custom configuration."""
    config = '''server {
    listen 80;
    root /usr/share/nginx/html;
    location = /release {
        return 200 "release #2 at $uri";
    }
}
'''
    with repository(bench, {"index.html": "static-root"}) as url:
        route = from_repo(bench, url, "static", 80, static_image="nginx:alpine")
        save(bench, route, custom_nginx_configuration=encoded(config))
        row = _deploy(bench, route)
        response(bench, row, 80, "/release", "release #2 at /release")
