import os
import subprocess

from ..bench import check, docker, name, wait
from ..deployment import create, encoded, queue
from ..running import host, inspect, running

REDIS = "redis:7.4.7-alpine"
SECOND = 10 ** 9


def _save(bench, app, **settings):
    bench.step = "Save application container settings"
    bench.api("PATCH", f"applications/{app}", 200, settings)


def _deploy(bench, app, failure="The container settings prevented deployment"):
    deployment = queue(bench, app)
    bench.step = "Wait for deployment with the selected container settings"

    def finished():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        check(status in ("queued", "in_progress", "finished"), failure)
        return status == "finished"

    wait(finished, "deployment with the selected container settings", 150)
    bench.step = "Inspect the deployed application container"

    def container():
        ids = docker("ps", "--filter", f"label=coolify.applicationUuid={app}",
                     "--format", "{{.ID}}").splitlines()
        return inspect(ids[0]) if len(ids) == 1 else None

    return wait(container, "one running application container", 45)


def _application(bench, *, deployment_failure="The container settings prevented deployment", **settings):
    host(bench)
    _, app, _, _ = create(bench)
    _save(bench, app, **settings)
    return _deploy(bench, app, deployment_failure)


def test_PRCO_01(bench):
    """Keep repeated scalar options and list options in the same application deployment."""
    hostname = name()
    row = _application(bench, custom_docker_run_options=(
        f"--hostname ignored-host --hostname='{hostname}' --shm-size 32m --shm-size=96m "
        "--dns 192.0.2.53 --dns=192.0.2.54 --add-host 'bench-alias=192.0.2.10' "
        "--cap-add CHOWN --cap-drop MKNOD --device /dev/null:/dev/bench-null:r "
        "--tmpfs /run/bench:rw,size=16777216 --pids-limit 128"))
    bench.step = "Compare scalar and list options in Docker inspect"
    config = row["HostConfig"]
    expected = (
        ("--hostname", row["Config"]["Hostname"] == hostname),
        ("--shm-size", config["ShmSize"] == 96 * 1024 ** 2),
        ("--dns", config["Dns"] == ["192.0.2.53", "192.0.2.54"]),
        ("--add-host", any(item in ("bench-alias:192.0.2.10", "bench-alias=192.0.2.10")
                           for item in config["ExtraHosts"] or [])),
        ("--cap-add", bool({"CHOWN", "CAP_CHOWN"} & set(config["CapAdd"] or []))),
        ("--cap-drop", bool({"MKNOD", "CAP_MKNOD"} & set(config["CapDrop"] or []))),
        ("--device", any(item["PathOnHost"] == "/dev/null"
                         and item["PathInContainer"] == "/dev/bench-null"
                         and item["CgroupPermissions"] == "r" for item in config["Devices"] or [])),
        ("--tmpfs", "/run/bench" in (config.get("Tmpfs") or {})
         or any(mount["Type"] == "tmpfs" and mount["Destination"] == "/run/bench" for mount in row["Mounts"])),
        ("--pids-limit", config["PidsLimit"] == 128),
    )
    changed = [option for option, applied in expected if not applied]
    check(not changed, "Docker options changed: " + ", ".join(changed))


def test_PRCO_02(bench):
    """Apply the last ulimit when it repeats an earlier value."""
    row = _application(bench, health_check_enabled=False,
                       deployment_failure="Deployment failed with repeated --ulimit",
                       custom_docker_run_options=(
                           "--ulimit nofile=1024:2048 --ulimit nofile=4096:8192 --ulimit 'nofile=1024:2048'"))
    bench.step = "Read the nofile limit from Docker inspect"
    limits = {item["Name"]: (item["Soft"], item["Hard"]) for item in row["HostConfig"]["Ulimits"] or []}
    check(limits.get("nofile") == (1024, 2048), "The last --ulimit nofile was discarded")


def test_PRCO_03(bench):
    """Apply the last quoted entrypoint when the option appears twice."""
    mode = "python -m http.server 8080 --directory"
    row = _application(bench, custom_docker_run_options=(
        f'--entrypoint "{mode} /etc" --entrypoint=\'{mode} /tmp\''))
    bench.step = "Read the entrypoint arguments from Docker inspect"
    check(row["Config"]["Entrypoint"] == mode.split() + ["/tmp"], "The last --entrypoint was discarded")


def test_PRCO_04(bench):
    """Apply explicit Docker boolean values together with zero limits and stop grace."""
    aliases = (name(), name())
    row = _application(bench, custom_docker_run_options="--init=0 --interactive=true --tty=true",
                       limits_memory="0", limits_cpus="0", stop_grace_period=7,
                       custom_network_aliases=", ".join(aliases))
    bench.step = "Read Docker boolean options, limits, aliases, and stop timeout"
    config = row["HostConfig"]
    check(config["Memory"] == 0, "The zero memory limit changed")
    check(config["NanoCpus"] == 0, "The zero CPU limit changed")
    check(row["Config"].get("StopTimeout") == 7, "The stop grace period changed")
    networks = row["NetworkSettings"]["Networks"]
    check(any(set(aliases) <= set(network.get("Aliases") or []) for network in networks.values()),
          "The container did not receive its network aliases")
    expected = (("--init", not config.get("Init")), ("--interactive", row["Config"]["OpenStdin"]),
                ("--tty", row["Config"]["Tty"]))
    changed = [option for option, applied in expected if not applied]
    check(not changed, "Docker options changed: " + ", ".join(changed))


def test_PRCO_05(bench):
    """Keep a dotted container name and its CPU set."""
    container = name() + ".fixture"
    cpu = str(min(os.sched_getaffinity(0)))
    row = _application(bench, is_consistent_container_name_enabled=True, custom_internal_name=container,
                       limits_cpuset=cpu)
    bench.step = "Read the custom name and CPU set from Docker inspect"
    check(row["Name"] == "/" + container, "The custom container name changed")
    check(row["HostConfig"]["CpusetCpus"] == cpu, "The dotted container name lost the CPU set")


def test_PRCO_06(bench):
    """Preserve special characters in a label that does not configure a proxy."""
    value = 'quoted "text", $price; =fixture'
    row = _application(bench, custom_labels=encoded("com.testbench.literal=" + value),
                       is_container_label_readonly_enabled=False, is_container_label_escape_enabled=True,
                       health_check_enabled=True, health_check_type="cmd", health_check_command="true")
    bench.step = "Read the custom health command and literal label from Docker inspect"
    check(row["Config"]["Healthcheck"]["Test"] == ["CMD-SHELL", "true"], "The custom health check command changed")
    check(row["Config"]["Labels"].get("com.testbench.literal") == value, "The custom label value changed")


def test_PRCO_07(bench):
    """Keep separate shell commands in multiline pre and post deployment hooks."""
    host(bench)
    _, app, _, _ = create(bench)
    bench.step = "Add a persistent volume for hook markers"
    bench.api("POST", f"applications/{app}/storages", 201,
              dict(type="persistent", name="hook-markers", mount_path="/hook-markers"))
    _deploy(bench, app)
    _save(bench, app, pre_deployment_command="echo one > /hook-markers/pre-one\necho two > /hook-markers/pre-two",
          post_deployment_command="echo one > /hook-markers/post-one\necho two > /hook-markers/post-two")
    row = _deploy(bench, app)
    bench.step = "Wait for the post-deployment marker on the inspected container"

    def read_marker(stage, number):
        try:
            return docker("exec", row["Id"], "cat", f"/hook-markers/{stage}-{number}")
        except subprocess.CalledProcessError:
            return None

    wait(lambda: read_marker("post", "two"), "the final post-deployment marker", 30)
    bench.step = "Check hook marker contents on the inspected container"
    failed = []
    for stage in ("pre", "post"):
        if (read_marker(stage, "one"), read_marker(stage, "two")) != ("one", "two"):
            failed.append(stage)
    check(not failed, "Deployment hooks changed: " + ", ".join(failed))


def test_PRCO_08(bench):
    """Use the uppercase Redis port directive in the real database health check."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create Redis with a custom port and resource limits"
    uuid = bench.api("POST", "databases/redis", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server, name=name(),
        image=REDIS, redis_conf=encoded("PORT 6391\n"), limits_memory="134217728b",
        limits_memory_reservation="65536k", limits_memory_swap="1g", limits_cpus="0.5",
    ))["uuid"]
    route = "databases/" + uuid
    bench.step = "Save and start Redis with custom health timings"
    bench.api("PATCH", route, 200, dict(health_check_start_period=11, health_check_retries=9))
    bench.api("POST", route + "/start", 200, {})
    row = running(bench, uuid)
    bench.step = "Read Redis resource and health settings from Docker inspect"
    config = row["HostConfig"]
    check(config["Memory"] == 128 * 1024 ** 2, "The Redis byte memory limit changed")
    check(config["MemoryReservation"] == 64 * 1024 ** 2, "The Redis kilobyte memory reservation changed")
    check(config["MemorySwap"] == 1024 ** 3, "The Redis gigabyte memory swap limit changed")
    check(config["NanoCpus"] == SECOND // 2, "The Redis CPU limit changed")
    health = row["Config"]["Healthcheck"]
    check(health["StartPeriod"] == 11 * SECOND and health["Retries"] == 9, "The Redis health check timing changed")
    check(health["Test"][2:4] == ["-p", "6391"], "The Redis health check lost the uppercase port directive")


def test_PRCO_09(bench):
    """Deploy an application with a HEAD health check and keep its timing."""
    row = _application(bench, deployment_failure="Deployment failed with the HEAD health check",
                       health_check_enabled=True, health_check_type="http", health_check_method="HEAD",
                       health_check_host="127.0.0.1", health_check_path="/index.html", health_check_port=8080,
                       health_check_start_period=3, health_check_retries=7)
    bench.step = "Read the HEAD health check from Docker inspect"
    health = row["Config"].get("Healthcheck") or {}
    test = health.get("Test") or []
    check(len(test) == 2 and test[0] == "CMD-SHELL" and "curl -s -I" in test[1],
          "The HTTP health check lost the HEAD method")
    check("http://127.0.0.1:8080/index.html" in test[1], "The HTTP health check lost the host, port, or path")
    check(health.get("StartPeriod") == 3 * SECOND and health.get("Retries") == 7,
          "The HTTP health check timing changed")
