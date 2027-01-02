"""Open the pages of a service, an application and a database and report each HTTP status."""

from ..bench import check, name
from ..deployment import encoded
from ..running import host, running
from .test_page_actions import _page_path

COMPOSE = "services:\n  web:\n    image: nginx:1.29.4-alpine\n"
PAGES = {
    "service": ("", "/environment-variables", "/storages", "/scheduled-tasks", "/logs", "/danger"),
    "application": ("", "/environment-variables"),
    "database": ("", "/environment-variables"),
}


def _status(page, path):
    reply = page.goto(path, wait_until="domcontentloaded", timeout=15000)
    return reply.status if reply else 0


def _place(bench):
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    return dict(project_uuid=project, environment_uuid=environment, server_uuid=server)


def _service(bench, where, compose=COMPOSE):
    return bench.api("POST", "services", 201, where | dict(name=name(), docker_compose_raw=encoded(compose)))["uuid"]


def test_PRPH_39(bench, page):
    """Open a service, an application and a database in the dashboard without a server error."""
    bench.step = "Create the three resources"
    where = _place(bench)
    uuids = {
        "service": _service(bench, where),
        "application": bench.api("POST", "applications/dockerimage", 201, where | dict(
            docker_registry_image_name="nginx", docker_registry_image_tag="1.29.4-alpine", ports_exposes="80",
            autogenerate_domain=False))["uuid"],
        "database": bench.api("POST", "databases/redis", 201, where | dict(name=name()))["uuid"],
    }
    seen = {}

    def sweep(stage):
        bench.step = "Open the pages " + stage
        for kind, uuid in uuids.items():
            base = _page_path(where["project_uuid"], where["environment_uuid"], kind, uuid)
            for part in PAGES[kind]:
                seen[stage, kind, part or "/general"] = _status(page, base + part)

    sweep("before the start")
    bench.step = "Start the service"
    bench.api("POST", f"services/{uuids['service']}/start", 200, {})
    running(bench, "web-" + uuids["service"])
    sweep("after the start")
    bad = [f"{kind}{part} {stage}: HTTP {status}" for (stage, kind, part), status in seen.items() if status != 200]
    check(not bad, f"Actual: {len(bad)} of {len(seen)} pages fail. " + ". ".join(bad))
