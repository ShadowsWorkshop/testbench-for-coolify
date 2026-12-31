"""Compare a Compose service that Coolify runs with what plain Docker Compose does with the same file."""
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import encoded
from ..running import IMAGE, host, inspect


def _web(extra=""):
    return f"services:\n  web:\n    image: {IMAGE}\n" + extra


def _reference(bench, compose):
    """Resolve the original file with plain Compose without starting another stack."""
    bench.step = "Resolve the original file with Docker Compose"
    with TemporaryDirectory(prefix="bench-compose-") as directory:
        path = Path(directory) / "compose.yml"
        path.write_text(compose, encoding="utf-8")
        try:
            resolved = json.loads(docker("compose", "--project-name", name(), "-f", str(path),
                                         "config", "--format", "json"))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError):
            raise CheckFailed("Docker Compose did not accept the reference file") from None
    return resolved["services"]["web"]


def _start(bench, compose):
    """Create and start the service. Return the running container."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create the service"
    uuid = bench.api("POST", "services", 201, {
        "project_uuid": project, "environment_name": "production", "server_uuid": server, "name": name(),
        "docker_compose_raw": encoded(compose)})["uuid"]
    bench.step = "Start the service"
    bench.api("POST", f"services/{uuid}/start", 200, {})

    def probe():
        row = inspect("web-" + uuid)
        return row if row and row["State"]["Running"] else None

    return wait(probe, "a running container", 90)


def _environment(bench, key, written):
    compose = _web(f"    environment:\n      {key}: {written}\n")
    expected = _reference(bench, compose)["environment"][key]
    container = _start(bench, compose)
    bench.step = "Compare the variable with Docker Compose"
    values = dict(item.split("=", 1) for item in container["Config"]["Env"])
    check(values.get(key) == expected, f"The value of {key} differs from Docker Compose")


def _label(bench, written):
    key = "com.example.value"
    compose = _web(f"    labels:\n      {key}: {written}\n")
    expected = _reference(bench, compose)["labels"][key]
    container = _start(bench, compose)
    bench.step = "Compare the label with Docker Compose"
    check(container["Config"]["Labels"].get(key) == expected, f"The label {key} differs from Docker Compose")


def test_PRPR_01(bench):
    """Keep an unquoted date in a variable as Docker Compose reads it."""
    _environment(bench, "PRPR_API_VERSION", "2024-02-01")


def test_PRPR_02(bench):
    """Keep every digit of a long unquoted number in a variable."""
    _environment(bench, "PRPR_ACCOUNT", "12345678901234567890")


def test_PRPR_03(bench):
    """Keep a number with a leading zero as Docker Compose reads it."""
    _environment(bench, "PRPR_MODE", "012")


def test_PRPR_04(bench):
    """Keep an unquoted date in a map label as Docker Compose reads it."""
    _label(bench, "2024-02-01")


def test_PRPR_05(bench):
    """Keep every digit of a long unquoted number in a map label."""
    _label(bench, "12345678901234567890")
