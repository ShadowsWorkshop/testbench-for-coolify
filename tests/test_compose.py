import base64
from pathlib import Path

from .bench import name
from .workloads import remove, service_action, service_http


def test_APP_02(bench):
    project = bench.project()
    marker = name()
    bench.step = "Create two-container Compose service"
    compose = Path("fixtures/compose.yml").read_text().replace("__TEST_MARKER__", marker)
    data = dict(project_uuid=project, environment_name="production", server_uuid=bench.server,
                name=name(), docker_compose_raw=base64.b64encode(compose.encode()).decode())
    service = bench.api("POST", "services", 201, data)["uuid"]
    service_action(bench, service, "start")
    bench.step = "Read the origin marker through the Compose gateway"
    service_http(service, "gateway", 8080, "/", marker)
    remove(bench, project, "services/" + service, [f"gateway-{service}", f"origin-{service}"])
