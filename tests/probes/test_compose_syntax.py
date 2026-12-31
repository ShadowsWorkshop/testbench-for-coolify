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


def test_PRPR_02(bench):
    """Keep every digit of a long unquoted number in a variable."""
    _environment(bench, "PRPR_ACCOUNT", "12345678901234567890")


# Name: written form and the other forms that a YAML reader can give it. Messages use only these words.
FORMS = {
    "PRPR_MODE": ("012", {"10": "read as octal 10", "12": "read as 12"}),
    "PRPR_OCTAL": ("0o12", {"10": "read as 10", "12": "read as 12"}),
    "PRPR_HEX": ("0x1F", {"31": "read as 31"}),
    "PRPR_GROUPED": ("1_000", {"1000": "read as 1000"}),
    "PRPR_EXPONENT": ("1e3", {"1000": "read as 1000", "1000.0": "read as 1000.0"}),
    "PRPR_FRACTION": (".5", {"0.5": "read as 0.5"}),
    "PRPR_PLUS": ("+5", {"5": "read as 5"}),
    "PRPR_TILDE": ("~", {"null": "read as the text null"}),
    "PRPR_NULL": ("null", {}),
    "PRPR_YES": ("yes", {"true": "read as true"}),
    "PRPR_ON": ("on", {"true": "read as true"}),
    "PRPR_PORTS": ("22:22", {"1342": "read as base 60"}),
    "PRPR_VERSION": ("1.10", {"1.1": "read as 1.1"}),
}


def _form(value, written, others):
    if value is None:
        return "not set"
    if value == "":
        return "empty"
    if value == written:
        return f"kept as {written}"
    return others.get(value, "another value")


def test_PRPR_03(bench):
    """Read numbers and words in variables as Docker Compose does."""
    lines = "".join(f"      {key}: {written}\n" for key, (written, _) in FORMS.items())
    compose = _web("    environment:\n" + lines)
    expected = _reference(bench, compose)["environment"]
    container = _start(bench, compose)
    bench.step = "Compare the variables with Docker Compose"
    values = dict(item.split("=", 1) for item in container["Config"]["Env"] if "=" in item)
    differences = [
        f"{key}: Docker Compose {_form(expected.get(key), written, others)}, "
        f"Coolify {_form(values.get(key), written, others)}"
        for key, (written, others) in FORMS.items() if values.get(key) != expected.get(key)]
    check(not differences, "; ".join(differences))


def test_PRPR_05(bench):
    """Keep every digit of a long unquoted number in a map label."""
    _label(bench, "12345678901234567890")
