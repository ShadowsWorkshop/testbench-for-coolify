import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from ..bench import CheckFailed, check, docker, name, wait
from ..running import IMAGE, inspect, service
from .test_running_compose import compose_config


def web(extra="", part="web"):
    return f"""  {part}:
    image: {IMAGE}
    environment:
      TEST_MARKER: fixture
""" + extra


def host_docker(message, *args):
    try:
        return docker(*args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed(message) from None


def _running_part(route, expected, part=None):
    project = "label=com.docker.compose.project=" + route.split("/")[1]
    filters = ["--filter", project]
    if part is not None:
        filters += ["--filter", "label=com.docker.compose.service=" + part]

    def find():
        ids = host_docker("Docker did not list the Compose containers", "container", "ls", "-q", *filters).splitlines()
        return inspect(ids[0]) if len(ids) == 1 else None

    return wait(find, expected, 90)


def test_PRSY_01(bench):
    """Apply env_file entries in order when the same file appears twice."""
    with TemporaryDirectory(prefix="bench-env-") as directory:
        first = Path(directory) / "first.env"
        second = Path(directory) / "second.env"
        first.write_text("PRSY_ORDER=first\n", encoding="utf-8")
        second.write_text("PRSY_ORDER=second\n", encoding="utf-8")
        compose = "services:\n" + web(f"""    env_file:
      - {first}
      - path: {second}
        required: true
      - {first}
""")
        expected = compose_config(bench, compose)["services"]["web"]["environment"]
        _, [container] = service(bench, compose, "web")
    bench.step = "Compare env_file precedence"
    check("PRSY_ORDER=" + expected["PRSY_ORDER"] in container["Config"]["Env"],
          "env_file changed PRSY_ORDER")


def test_PRSY_02(bench):
    """Start with an explicitly empty tmpfs list."""
    compose = "services:\n" + web("    tmpfs: []\n")
    expected = compose_config(bench, compose)["services"]["web"]
    _, [container] = service(bench, compose, "web")
    bench.step = "Compare the tmpfs mount count"
    check(len(container["HostConfig"]["Tmpfs"] or {}) == len(expected.get("tmpfs") or []),
          "tmpfs mount count differs")


def test_PRSY_03(bench):
    """Treat an empty profiles list as active and leave optional profiled dependencies stopped."""
    compose = "services:\n" + web("""    profiles: []
    depends_on:
      helper:
        condition: service_started
        required: false
""") + web("    profiles: [manual]\n", "helper")
    expected = compose_config(bench, compose)["services"]
    route, [container] = service(bench, compose, "web")
    bench.step = "Compare the active services selected by profiles"
    check(container["Config"]["Labels"].get("com.docker.compose.service") in expected,
          "profiles omitted the default service")
    helper = inspect("helper-" + route.split("/")[1])
    check(bool(helper and helper["State"]["Running"]) == ("helper" in expected),
          "profiles changed the optional depends_on service")


def test_PRSY_04(bench):
    """Start with an empty configs list and mount a file-backed secret."""
    with TemporaryDirectory(prefix="bench-secret-") as directory:
        path = Path(directory) / "fixture.txt"
        path.write_text("fixture\n", encoding="utf-8")
        compose = "services:\n" + web("""    configs: []
    secrets:
      - source: sample
        target: /run/secrets/probe
""") + f"""secrets:
  sample:
    file: {path}
"""
        expected = compose_config(bench, compose)["services"]["web"]
        _, [container] = service(bench, compose, "web")
        bench.step = "Compare the file-backed secrets mount"
        check(any(mount["Destination"] == expected["secrets"][0]["target"] and not mount["RW"]
                  for mount in container["Mounts"]), "secrets target or read_only differs")


def test_PRSY_05(bench):
    """Start with an empty secrets list and mount a config by its short name."""
    compose = "services:\n" + web("""    secrets: []
    configs: [sample]
""") + """configs:
  sample:
    content: |
      fixture
"""
    expected = compose_config(bench, compose)
    _, [container] = service(bench, compose, "web")
    bench.step = "Compare the short-form configs mount"
    entry = expected["services"]["web"]["configs"][0]
    target = entry.get("target") or "/" + entry["source"]
    check(any(mount["Destination"] == target and not mount["RW"]
              for mount in container["Mounts"]), "configs target or read_only differs")


def test_PRSY_06(bench):
    """Keep capitals and a dot in a Compose service name."""
    compose = "services:\n" + web(part="Core.Node")
    expected = compose_config(bench, compose)["services"]
    route, _ = service(bench, compose)
    bench.step = "Inspect the Compose service with capitals and a dot"
    row = _running_part(route, "a running Compose service with capitals and a dot")
    check(row["Config"]["Labels"].get("com.docker.compose.service") in expected,
          "The Compose service name lost its capitals or dot")


def test_PRSY_07(bench):
    """Publish ports from a Compose override list."""
    compose = "services:\n" + web("""    ports: !override
      - target: 8080
        published: "18933"
        host_ip: 127.0.0.1
        protocol: tcp
""")
    [expected] = compose_config(bench, compose)["services"]["web"]["ports"]
    _, [container] = service(bench, compose, "web")
    bench.step = "Compare the overridden ports binding"
    target = f"{expected['target']}/{expected['protocol']}"
    entry = {"HostIp": expected["host_ip"], "HostPort": str(expected["published"])}
    check(entry in (container["HostConfig"]["PortBindings"] or {}).get(target, []),
          "ports override binding differs")


def test_PRSY_08(bench):
    """Keep the external network alias and storage mounts with named volume driver options."""
    network, volume = name(), name()
    bench.step = "Create an external network and volume for this service"
    host_docker("External networks fixture failed", "network", "create", network)
    host_docker("External volumes fixture failed", "volume", "create", volume)
    compose = "services:\n" + web("""    networks:
      existing:
        aliases: [probe-alias]
    volumes:
      - existing:/probe-existing:ro
      - type: volume
        source: cache_data
        target: /probe-cache
        read_only: true
""") + web("    networks: [existing]\n", "worker") + f"""networks:
  existing:
    external: true
    name: {network}
volumes:
  existing:
    external: true
    name: {volume}
  cache_data:
    driver: local
    driver_opts:
      type: tmpfs
      device: tmpfs
      o: size=8m
"""
    expected = compose_config(bench, compose)
    _, (container, worker) = service(bench, compose, "web", "worker")
    bench.step = "Compare external networks and volume driver options"
    network_name = expected["networks"]["existing"]["name"]
    joined = container["NetworkSettings"]["Networks"].get(network_name)
    aliases = expected["services"]["web"]["networks"]["existing"]["aliases"]
    check(joined and set(aliases).issubset(joined["Aliases"] or []), "networks aliases differ")
    check(network_name in worker["NetworkSettings"]["Networks"], "The short networks entry differs")
    mounts = {mount["Destination"]: mount for mount in container["Mounts"]}
    for entry in expected["services"]["web"]["volumes"]:
        mount = mounts.get(entry["target"])
        check(mount and mount["Type"] == "volume" and mount["RW"] != entry["read_only"],
              "volumes target, type or read_only differs")
    check(mounts["/probe-existing"]["Name"] == expected["volumes"]["existing"]["name"],
          "The external volumes name differs")
    try:
        [volume_info] = json.loads(host_docker("Docker did not inspect the volume", "volume", "inspect",
                                             mounts["/probe-cache"]["Name"]))
    except ValueError:
        raise CheckFailed("Docker did not return volume details") from None
    check(volume_info["Options"] == expected["volumes"]["cache_data"]["driver_opts"],
          "volumes driver_opts differ")


def test_PRSY_09(bench):
    """Keep port bindings and runtime options from raw Compose."""
    compose = "services:\n" + web("""    ports:
      - "127.0.0.1:18931:8080"
      - target: 8081
        published: "18932"
        host_ip: 127.0.0.1
        protocol: udp
    extra_hosts:
      prsy-map: "192.0.2.2"
    ulimits:
      nofile:
        soft: 1024
        hard: 2048
    tmpfs:
      - /probe-tmp:rw,size=1m
    healthcheck:
      test: [CMD, "true"]
    logging:
      driver: json-file
      options:
        max-size: 2m
    deploy:
      replicas: 1
      resources:
        limits:
          cpus: "0.5"
          memory: "67108864"
""") + web("""    extra_hosts:
      - prsy-list=192.0.2.3
""", "worker") + web("""    deploy:
      replicas: 0
""", "scaled")
    expected = compose_config(bench, compose)["services"]
    route, (container, worker) = service(bench, compose, "web", "worker")
    bench.step = "Compare port bindings and runtime options"
    web_ref = expected["web"]
    runtime = container["HostConfig"]
    for port in web_ref["ports"]:
        slot = f"{port['target']}/{port['protocol']}"
        entry = {"HostIp": port["host_ip"], "HostPort": str(port["published"])}
        check(entry in (runtime["PortBindings"] or {}).get(slot, []), "ports bindings differ")
    for actual, ref, hostname in [(container, web_ref, "prsy-map"), (worker, expected["worker"], "prsy-list")]:
        hosts = {item.replace("=", ":", 1) for item in (actual["HostConfig"]["ExtraHosts"] or [])}
        entries = ref["extra_hosts"]
        if isinstance(entries, dict):
            addresses = entries[hostname]
            if isinstance(addresses, str):
                addresses = [addresses]
            entries = [hostname + ":" + address for address in addresses]
        check({item.replace("=", ":", 1) for item in entries} == hosts, "extra_hosts differ")
    limit = web_ref["ulimits"]["nofile"]
    check({"Name": "nofile", "Soft": limit["soft"], "Hard": limit["hard"]} in (runtime["Ulimits"] or []),
          "ulimits nofile differs")
    [tmpfs] = web_ref["tmpfs"]
    target, _, options = tmpfs.partition(":")
    observed = (runtime["Tmpfs"] or {}).get(target, "")
    check(set(observed.split(",")) == set(options.split(",")), "tmpfs options differ")
    check((container["Config"].get("Healthcheck") or {}).get("Test") == web_ref["healthcheck"]["test"],
          "healthcheck test differs")
    logging = web_ref["logging"]
    check(runtime["LogConfig"]["Type"] == logging["driver"]
          and runtime["LogConfig"]["Config"].get("max-size") == logging["options"]["max-size"],
          "logging driver or options differ")
    limits = web_ref["deploy"]["resources"]["limits"]
    check(runtime["NanoCpus"] == int(float(limits["cpus"]) * 1_000_000_000),
          "deploy limits cpus differs")
    check(runtime["Memory"] == int(limits["memory"]), "deploy limits memory differs")
    scaled = inspect("scaled-" + route.split("/")[1])
    check(int(scaled is not None) == expected["scaled"]["deploy"]["replicas"],
          "deploy.replicas changed the container count")


def test_PRSY_10(bench):
    """Keep a disabled healthcheck with an explicitly empty test list."""
    compose = "services:\n" + web("""    healthcheck:
      disable: true
      test: []
""")
    expected = compose_config(bench, compose)["services"]["web"]["healthcheck"]
    _, [container] = service(bench, compose, "web")
    bench.step = "Compare the disabled healthcheck"
    actual = (container["Config"].get("Healthcheck") or {}).get("Test")
    check((actual in (None, [], ["NONE"])) == expected["disable"], "healthcheck disable differs")


def test_PRSY_11(bench):
    """Resolve network_mode container references to a named Compose container."""
    custom = name()
    compose = "services:\n" + web(f"    container_name: {custom}\n", "core") + web(f"""    depends_on: [core]
    network_mode: container:{custom}
    command: [sleep, "3600"]
""")
    expected = compose_config(bench, compose)["services"]
    kind, _, target = expected["web"]["network_mode"].partition(":")
    check(kind == "container" and target == expected["core"]["container_name"],
          "The reference network_mode does not match container_name")
    route, _ = service(bench, compose)
    bench.step = "Find the target of the container network reference"
    core = _running_part(route, "a running target for the container network reference", "core")
    bench.step = "Inspect the service that shares the target network"
    row = _running_part(route, "a running service with network_mode container", "web")
    actual_kind, _, actual_target = row["HostConfig"]["NetworkMode"].partition(":")
    check(actual_kind == kind and actual_target in (core["Id"], core["Name"].lstrip("/")),
          "network_mode container no longer resolves container_name")
