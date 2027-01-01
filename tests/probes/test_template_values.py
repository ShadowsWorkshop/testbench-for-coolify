"""Check storage, cache login and published ports for shipped one-click templates.

The catalog scan compared generated references, named dependencies, health command
form, listener settings, published ports and storage targets. No absent dependency
was found. Pingvin Share with ClamAV has a health dependency without a Compose
probe, but it is excluded from the catalog and its image can supply one.
Go with SQLite skips these catalog probes because of #13207.

PRRT-94 Faraday: templates/compose/faraday.yaml:9–16,50–54.
PRRT-95 Langflow: templates/compose/langflow.yaml:25–42.
PHP bootstrap/helpers/parsers.php:3394–3419 passes through the mount target.
Go backend/internal/compose/service.go:202–210 and parser.go:438–446 do the same.
The PostgreSQL image uses a different PGDATA. Faraday can fail at startup, and
Langflow can put data in an anonymous volume instead of its named volume.

PRRT-96 Swetrix: templates/compose/swetrix.yaml:126–156.
PRRT-97 Heyform: templates/compose/heyform.yaml:24–26,44–56.
PHP app/Actions/Service/StartService.php:29–57,74–86 and Go
backend/internal/jobs/deploysvc/start.go:118–155 hand the template to Compose.
The app sends a password, but the cache command does not set one. Heyform also
puts the KeyDB health command into separate CMD-SHELL arguments.

PRRT-98 Mosquitto: templates/compose/mosquitto.yaml:12–34,46–48.
PHP bootstrap/helpers/parsers.php:3927–3959 and Go
backend/internal/compose/service.go:245–253 generate an HTTP route. The stock
Traefik entry points are HTTP and HTTPS (PHP bootstrap/helpers/proxy.php:816–822,
Go backend/internal/proxy/config.go:294–300). The template needs a raw TCP route
for its default MQTT listener on 1883 and publishes only 8883.
"""

import json
import os
from pathlib import PurePosixPath
import re
import subprocess

import pytest

from ..bench import CheckFailed, check, docker, name, wait
from .test_templates import compose_config, compose_text, create, location


def _template(bench, template):
    if not bench.php and os.environ.get("DATABASE") == "sqlite":
        pytest.skip("One-click service creation on Go with SQLite is covered by #13207")
    route = create(bench, location(bench), template)
    bench.step = "Read the generated Compose configuration of the stopped service"
    row = bench.api("GET", route)
    text = compose_text(row.get("docker_compose"))
    check(text, "The service has no generated Compose file")
    variables = {item["key"]: item["value"] for item in bench.api("GET", route + "/envs")
                 if isinstance(item.get("value"), str)}
    # A service that never started has no .env file, and Compose refuses to read its list entry.
    text = re.sub(r"(?m)^( +)env_file:.*\n(?:\1 *- .*\n)*", "", text)
    config = compose_config(text, variables)
    check(isinstance(config, dict), f"Docker Compose could not render the generated file: {config}")
    return config["services"]


def _postgres_storage(bench, template, part):
    service = _template(bench, template)[part]
    image = service["image"]
    bench.step = "Read the data directory from the template PostgreSQL image"
    try:
        try:
            raw = docker("image", "inspect", image, "--format", "{{json .Config.Env}}")
        except subprocess.CalledProcessError:
            subprocess.run(["docker", "pull", image], check=True, capture_output=True, timeout=100)
            raw = docker("image", "inspect", image, "--format", "{{json .Config.Env}}")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("Could not read the pinned PostgreSQL image on the runner") from None
    defaults = dict(line.split("=", 1) for line in json.loads(raw))
    pgdata = service.get("environment", {}).get("PGDATA") or defaults.get("PGDATA")
    check(pgdata and PurePosixPath(pgdata).is_absolute(), "The PostgreSQL image has no absolute PGDATA")
    bench.step = "Check that the template places PostgreSQL data on a named volume"
    mounts = [mount for mount in service.get("volumes", [])
              if mount["type"] == "volume" and mount.get("source")]
    check(mounts, "The template did not provide a named PostgreSQL volume")
    check(any(PurePosixPath(pgdata).is_relative_to(mount["target"]) for mount in mounts),
          "PostgreSQL PGDATA is outside all of the template's named volumes")


def test_PRRT_94(bench):
    """Mount Faraday's named database volume over the PostgreSQL data directory."""
    _postgres_storage(bench, "faraday", "postgresql")


def test_PRRT_95(bench):
    """Mount Langflow's named database volume over the PostgreSQL data directory."""
    _postgres_storage(bench, "langflow", "postgres")


def _cache_login(bench, template, app_name, cache_name, binary, password_key):
    services = _template(bench, template)
    app = services[app_name]
    cache = services[cache_name]
    client_password = app.get("environment", {}).get("REDIS_PASSWORD")
    check(client_password and client_password == cache.get("environment", {}).get(password_key),
          "The template does not give the app and cache the same password")
    fixture_password = "prrt-fixture-password"
    command = cache.get("command") or []
    check(isinstance(command, list), "Docker Compose did not return the cache command as arguments")
    args = [arg.replace(client_password, fixture_password) for arg in command]
    check(not cache.get("entrypoint") and not any(
        mount["target"] != "/data" for mount in cache.get("volumes", [])),
        "The template now uses an additional cache configuration")
    container = name()
    bench.step = "Start only the cache from the template on an isolated network"
    try:
        subprocess.run(["docker", "run", "-d", "--rm", "--network", "none", "--name", container,
                        "-e", f"{password_key}={fixture_password}", cache["image"], *args],
                       check=True, capture_output=True, timeout=100)
        bench.step = "Try the configured password against the cache listener"

        def reply():
            try:
                answer = docker("exec", container, binary, "AUTH", fixture_password)
            except subprocess.CalledProcessError:
                return None
            if answer == "OK":
                return "accepted"
            if "no password" in answer.lower() or "without any password" in answer.lower():
                return "server has no password"
            if "WRONGPASS" in answer:
                return "server rejected configured password"
            return None

        outcome = wait(reply, "a cache authentication reply", 25)
        check(outcome == "accepted", f"The app cannot authenticate to the cache: {outcome}")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("Could not start the template cache on the runner") from None
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=15)


def test_PRRT_96(bench):
    """Accept the generated Redis password used by the Swetrix API."""
    _cache_login(bench, "swetrix", "swetrix-api", "redis", "redis-cli", "REDIS_PASSWORD")


def test_PRRT_97(bench):
    """Accept the generated KeyDB password used by Heyform."""
    _cache_login(bench, "heyform", "heyform", "keydb", "keydb-cli", "KEYDB_PASSWORD")


def test_PRRT_98(bench):
    """Publish the raw MQTT listener of the default Mosquitto template."""
    service = _template(bench, "mosquitto")["mosquitto"]
    bench.step = "Compare the default MQTT listener with the host's raw TCP port mappings"
    check(service.get("environment", {}).get("REQUIRE_CERTIFICATE") == "false",
          "The template no longer defaults to plain MQTT")
    check(any(port.get("protocol", "tcp") == "tcp" and str(port.get("target")) == "1883"
              and port.get("published") for port in service.get("ports", [])),
          "The default MQTT listener on TCP 1883 has no host port mapping")
