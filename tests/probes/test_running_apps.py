import subprocess

from ..bench import check, docker, wait
from ..deployment import containers, create, queue, wait_for_deployment
from ..running import application, host, inspect, redeploy, serves

# Stays up without a port and stops at once on Docker's stop signal.
IDLE = ('CMD ["python", "-c", "import signal, sys, time; '
        'signal.signal(signal.SIGTERM, lambda *_: sys.exit(0)); time.sleep(86400)"]\n')


def prepare(bench, **options):
    """Create a fixture application without deploying it. Return its route."""
    host(bench)
    _, app, _, _ = create(bench, **options)
    return "applications/" + app


def patch(bench, route, **fields):
    bench.step = "Save the application settings"
    bench.api("PATCH", route, 200, fields)


def file_bytes(container, path):
    """Read a file in a container as bytes, without the trimming of docker()."""
    code = "import sys; print(open(sys.argv[1], 'rb').read().hex())"
    try:
        return bytes.fromhex(docker("exec", container["Id"], "python", "-c", code, path))
    except subprocess.CalledProcessError:
        check(False, "The expected file is not readable in the container")


def build_value(bench, value, literal):
    """Build an image that stores one build variable in a file and return the stored bytes."""
    dockerfile = ("FROM python:3.12.11-alpine3.22 AS build\n"
                  "ARG BENCH_BUILD\n"
                  'RUN printf %s "$BENCH_BUILD" > /built\n'
                  "FROM python:3.12.11-alpine3.22\n"
                  "COPY --from=build /built /built\n" + IDLE)
    route = prepare(bench, dockerfile=dockerfile)
    patch(bench, route, health_check_enabled=False)
    bench.step = "Save the build variable"
    bench.api("POST", route + "/envs", 201,
              dict(key="BENCH_BUILD", value=value, is_literal=literal, is_buildtime=True, is_runtime=False))
    return file_bytes(redeploy(bench, route), "/built")


def file_storage(bench, route, content):
    bench.step = "Create a file storage"
    data = dict(type="file", mount_path="/bench/setting.txt", content=content)
    return bench.api("POST", route + "/storages", 201, data)["uuid"]


def test_PRAP_01(bench):
    """Publish the mapped port of a deployed application."""
    _, marker, _ = application(bench, ports_mappings="18101:8080")
    serves(bench, 18101, marker)


def test_PRAP_02(bench):
    """Pass quotes and backslashes of a build variable to the image build unchanged."""
    value = 'it\'s "bench" in C:\\bench'
    built = build_value(bench, value, literal=False)
    check(built == value.encode(), "The image build received a changed build variable")


def test_PRAP_03(bench):
    """Keep the closing quote of a literal build variable in the image build."""
    value = "bench 'quoted'"
    built = build_value(bench, value, literal=True)
    check(built == value.encode(), "The image build received a changed literal build variable")


def test_PRAP_04(bench):
    """Write a file storage whose content is the single character 0."""
    route = prepare(bench)
    file_storage(bench, route, "0")
    container = redeploy(bench, route)
    check(file_bytes(container, "/bench/setting.txt") == b"0", "The mounted file does not contain 0")


def test_PRAP_05(bench):
    """Empty a mounted file after its file storage content is cleared and redeployed."""
    route = prepare(bench)
    storage = file_storage(bench, route, "bench-before")
    container = redeploy(bench, route)
    check(file_bytes(container, "/bench/setting.txt") == b"bench-before", "The first content was not mounted")
    bench.step = "Clear the file content"
    bench.api("PATCH", route + "/storages", 200, dict(type="file", uuid=storage, content=""))
    container = redeploy(bench, route)
    bench.step = "Wait for the cleared file in the container"
    wait(lambda: file_bytes(container, "/bench/setting.txt") == b"", "an empty mounted file", 30)


def test_PRAP_06(bench):
    """Keep the final newline of file storage content in the mounted file."""
    content = "bench-first\nbench-second\n"
    route = prepare(bench)
    file_storage(bench, route, content)
    container = redeploy(bench, route)
    check(file_bytes(container, "/bench/setting.txt") == content.encode(),
          "The mounted file differs from the saved content")


def test_PRAP_07(bench):
    """Deploy custom Docker options that repeat one added capability."""
    options = "--cap-add NET_ADMIN --cap-add NET_ADMIN --cap-add SYS_TIME"
    _, _, container = application(bench, custom_docker_run_options=options)
    added = {cap.removeprefix("CAP_") for cap in container["HostConfig"]["CapAdd"] or []}
    check({"NET_ADMIN", "SYS_TIME"} <= added, "An added capability is missing in the container")


def test_PRAP_08(bench):
    """Apply a ulimit custom Docker option that has one value."""
    _, _, container = application(bench, custom_docker_run_options="--ulimit nofile=2048")
    limits = [(u["Name"], u["Soft"], u["Hard"]) for u in container["HostConfig"]["Ulimits"] or []]
    check(("nofile", 2048, 2048) in limits, "The nofile limit is not set on the container")


def test_PRAP_09(bench):
    """Apply the saved CPU and memory limits to the running container."""
    _, _, container = application(
        bench, limits_memory="256m", limits_memory_reservation="128m", limits_memory_swap="512m",
        limits_cpus="0.5", limits_cpuset="0", limits_cpu_shares=512)
    expected = dict(Memory=256 * 1024 ** 2, MemoryReservation=128 * 1024 ** 2, MemorySwap=512 * 1024 ** 2,
                    NanoCpus=500_000_000, CpusetCpus="0", CpuShares=512)
    wrong = [key for key, value in expected.items() if container["HostConfig"][key] != value]
    check(not wrong, f"Container limits differ for {', '.join(wrong)}")


def test_PRAP_10(bench):
    """Keep the previous container running when the new health check fails."""
    route, _, old = application(
        bench, health_check_enabled=True, health_check_host="127.0.0.1", health_check_path="/",
        health_check_interval=1, health_check_timeout=2, health_check_retries=20, health_check_start_period=0)
    app = route.split("/")[1]
    # A slow runner needs the retries above. Only the deployment that must fail stays strict.
    patch(bench, route, health_check_path="/bench-missing", health_check_retries=2)
    wait_for_deployment(bench, queue(bench, app), "failed")
    bench.step = "Check that only the previous container remains"
    wait(lambda: len(containers(app)) == 1, "one application container", 60)
    row = inspect(containers(app)[0])
    check(row and row["Id"] == old["Id"] and row["State"]["Running"],
          "The previous container did not stay in service")


def test_PRAP_11(bench):
    """Keep the data of a persistent storage after a second deployment."""
    route = prepare(bench)
    bench.step = "Create a persistent storage"
    bench.api("POST", route + "/storages", 201, dict(type="persistent", name="data", mount_path="/bench-data"))
    first = redeploy(bench, route)
    bench.step = "Write a file into the storage"
    docker("exec", first["Id"], "python", "-c", "open('/bench-data/kept.txt', 'w').write('bench-kept')")
    second = redeploy(bench, route)
    check(second["Id"] != first["Id"], "The second deployment did not replace the container")
    check(file_bytes(second, "/bench-data/kept.txt") == b"bench-kept", "The stored file was lost")
