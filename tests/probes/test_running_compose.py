import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from ..bench import CheckFailed, check, docker, name
from ..running import IMAGE, service


def compose_config(bench, compose):
    """Resolve the same file with plain Compose without starting another stack."""
    bench.step = "Resolve the original file with Docker Compose"
    with TemporaryDirectory(prefix="bench-compose-") as directory:
        path = Path(directory) / "compose.yml"
        path.write_text(compose, encoding="utf-8")
        try:
            return json.loads(docker("compose", "--project-name", name(), "-f", str(path),
                                     "config", "--format", "json"))
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError):
            raise CheckFailed("Docker Compose did not return a reference configuration") from None


def web(extra="", part="web"):
    return f"""  {part}:
    image: {IMAGE}
    environment:
      TEST_MARKER: fixture
""" + extra


def environment(container):
    return dict(entry.partition("=")[::2] for entry in container["Config"]["Env"])


def volume_at(container, target):
    return next((mount["Name"] for mount in container["Mounts"]
                 if mount["Destination"] == target and mount["Type"] == "volume"), None)


def test_PRCP_01(bench):
    """Join the declared default network when a service omits networks."""
    network = name()
    compose = "services:\n" + web() + f"""networks:
  default:
    name: {network}
    internal: true
"""
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web")
    bench.step = "Check the running service on the default network"
    expected = reference["networks"]["default"]["name"]
    check(expected in container["NetworkSettings"]["Networks"],
          "The service did not join the declared default network")


def test_PRCP_02(bench):
    """Mount the exact Docker volume name declared in a Compose file."""
    volume = name()
    compose = "services:\n" + web("    volumes: [cache:/cache:ro]\n") + f"""volumes:
  cache:
    name: {volume}
"""
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web")
    bench.step = "Check the mounted Docker volume name"
    check(volume_at(container, "/cache") == reference["volumes"]["cache"]["name"],
          "The mounted volume does not use the declared Docker name")


def test_PRCP_03(bench):
    """Keep named volumes separate when their keys differ only in case."""
    compose = "services:\n" + web("""    volumes:
      - Cache:/upper
      - cache:/lower
""") + """volumes:
  Cache:
  cache:
"""
    reference = compose_config(bench, compose)
    check(reference["volumes"]["Cache"]["name"] != reference["volumes"]["cache"]["name"],
          "Docker Compose did not resolve two distinct volumes")
    _, [container] = service(bench, compose, "web")
    bench.step = "Check that each mount has separate storage"
    upper = volume_at(container, "/upper")
    lower = volume_at(container, "/lower")
    check(upper and lower and upper != lower, "Two distinct Compose volume keys share a Docker volume")


def test_PRCP_04(bench):
    """Inherit an explicit restart policy from a service in the same Compose file."""
    compose = "services:\n" + web("    restart: on-failure:3\n", part="base") + """  worker:
    extends:
      service: base
"""
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "worker")
    bench.step = "Read the inherited restart policy"
    mode, _, retry_limit = reference["services"]["worker"]["restart"].partition(":")
    policy = container["HostConfig"]["RestartPolicy"]
    check(policy["Name"] == mode and str(policy["MaximumRetryCount"]) == retry_limit,
          "The running container lost the inherited restart policy")


def test_PRCP_05(bench):
    """Start a service that inherits its network mode through extends."""
    compose = "services:\n" + web("    network_mode: none\n", part="base") + """  worker:
    extends:
      service: base
"""
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "worker")
    bench.step = "Read the inherited network mode"
    check(container["HostConfig"]["NetworkMode"] == reference["services"]["worker"]["network_mode"],
          "The running container lost the inherited network mode")


def test_PRCP_06(bench):
    """Start with an explicit empty command and a custom entrypoint."""
    compose = "services:\n" + web("""    entrypoint: [sleep, '3600']
    command: []
""")
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web")
    bench.step = "Read the command passed to the container entrypoint"
    expected = reference["services"]["web"].get("command") or []
    check((container["Config"]["Cmd"] or []) == expected,
          "The container command differs from plain Docker Compose")


def test_PRCP_07(bench):
    """Apply a variable fallback only at the reference that declares it."""
    compose = "services:\n" + web("""      PRCP_WITH_DEFAULT: ${PRCP_UNSET_INPUT:-fallback}
      PRCP_WITHOUT_DEFAULT: ${PRCP_UNSET_INPUT}
""")
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web")
    bench.step = "Compare the two references to the same Compose variable"
    expected = reference["services"]["web"]["environment"]
    actual = environment(container)
    check(all(actual.get(key) == expected[key] for key in ("PRCP_WITH_DEFAULT", "PRCP_WITHOUT_DEFAULT")),
          "Compose variable references did not keep their own fallback rules")


def test_PRCP_08(bench):
    """Use the declared volume options when a variable selects a long-form volume source."""
    compose = "services:\n" + web("""    volumes:
      - type: volume
        source: ${PRCP_VOLUME:-cache}
        target: /cache
        read_only: true
""") + """volumes:
  cache:
    labels:
      org.testbench.purpose: cache
"""
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web")
    bench.step = "Compare the mounted volume labels with the selected declaration"
    volume = volume_at(container, "/cache")
    check(volume, "The selected named volume was not mounted")
    try:
        [mounted] = json.loads(docker("volume", "inspect", volume))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, json.JSONDecodeError):
        raise CheckFailed("Docker did not return the mounted volume configuration") from None
    expected = reference["volumes"]["cache"]["labels"]["org.testbench.purpose"]
    check((mounted["Labels"] or {}).get("org.testbench.purpose") == expected,
          "The selected volume lost its declared label")


def test_PRCP_09(bench):
    """Keep a quoted numeric key in a Compose label map."""
    compose = "services:\n" + web("""    labels:
      '0': zero
""")
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web")
    bench.step = "Check the label on the running container"
    check(container["Config"]["Labels"].get("0") == reference["services"]["web"]["labels"]["0"],
          "The container lost the numeric label key")


def test_PRCP_10(bench):
    """Pass the same unquoted date to the container as plain Compose."""
    compose = "services:\n" + web("      PRCP_RELEASE_DATE: 2026-12-31\n")
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web")
    bench.step = "Compare the date value in the container environment"
    expected = reference["services"]["web"]["environment"]["PRCP_RELEASE_DATE"]
    check(environment(container).get("PRCP_RELEASE_DATE") == expected,
          "The container environment date differs from plain Docker Compose")


def test_PRCP_11(bench):
    """Publish the interpolated TCP port and the UDP port on the specified address."""
    compose = "services:\n" + web("""    ports:
      - "127.0.0.1:${PRCP_TCP_PORT:-18700}:8080"
      - "127.0.0.1:18701:8081/udp"
""")
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web")
    bench.step = "Compare the published Docker port bindings"
    bindings = container["HostConfig"]["PortBindings"]
    for port in reference["services"]["web"]["ports"]:
        target = f"{port['target']}/{port['protocol']}"
        expected = {"HostIp": port["host_ip"], "HostPort": str(port["published"])}
        check(expected in bindings.get(target, []), "A published port differs from plain Docker Compose")


def test_PRCP_12(bench):
    """Read an inline config in a service with a dotted name and a shared name prefix."""
    compose = "services:\n" + web() + web("""    depends_on: [web]
    configs:
      - source: message
        target: /probe-message
""", part="web.v2-worker_1") + """configs:
  message:
    content: |
      inline fixture
"""
    reference = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web.v2-worker_1")
    bench.step = "Read the config file from the running container"
    try:
        digest = docker("exec", container["Id"], "sha256sum", "/probe-message").partition(" ")[0]
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The config file could not be read from the running container") from None
    content = reference["configs"]["message"]["content"].encode("utf-8")
    check(digest == hashlib.sha256(content).hexdigest(),
          "The mounted config content differs from plain Docker Compose")
