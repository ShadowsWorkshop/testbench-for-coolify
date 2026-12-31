"""The audit log as a record of normal work through the API."""
from urllib.parse import urlencode

from ..bench import check, name


def _events(bench, search):
    bench.step = "Read the audit events"
    reply = bench.api("GET", "audit-events?" + urlencode({"search": search, "per_page": 100}))
    return reply["data"] if isinstance(reply, dict) else reply


def _count(bench, search, action, **fields):
    return sum(row.get("action") == action and all(row.get(key) == value for key, value in fields.items())
               for row in _events(bench, search))


def _once(bench, search, action, **fields):
    found = _count(bench, search, action, **fields)
    check(found == 1, f"Expected one audit event for the action, got {found}")


def _payload(bench, **fields):
    project = bench.project()
    bench.step = "Find the localhost server"
    server = next(s["uuid"] for s in bench.api("GET", "servers") if s["name"] == "localhost")
    return dict(project_uuid=project, environment_name="production", server_uuid=server, name=name()) | fields


def _app(bench):
    data = _payload(bench, docker_registry_image_name="localhost:5000/testbench",
                    docker_registry_image_tag="1", ports_exposes="8080", autogenerate_domain=False)
    bench.step = "Create a stopped Docker image application"
    return data["name"], bench.api("POST", "applications/dockerimage", 201, data)["uuid"]


def _tag(bench):
    tag = name()
    bench.step = "Create a tag"
    return tag, bench.api("POST", "tags", 201, {"name": tag})["uuid"]


def _environment(bench):
    environment = name()
    route = f"projects/{bench.project()}/environments"
    bench.step = "Create an environment"
    bench.api("POST", route, 201, {"name": environment})
    return environment, route


def test_PRAE_01(bench):
    """Write one audit event when a tag is created."""
    tag, uuid = _tag(bench)
    _once(bench, tag, "created", resource_uuid=uuid)


def test_PRAE_02(bench):
    """Write one audit event when an application is created."""
    application, uuid = _app(bench)
    _once(bench, application, "created", resource_uuid=uuid)


def test_PRAE_03(bench):
    """Write one audit event when an application is deleted."""
    application, uuid = _app(bench)
    bench.step = "Delete the application"
    bench.api("DELETE", "applications/" + uuid)
    _once(bench, application, "deleted", resource_uuid=uuid)


def test_PRAE_04(bench):
    """Write one audit event when a database description is changed."""
    data = _payload(bench, instant_deploy=False)
    bench.step = "Create a stopped database"
    uuid = bench.api("POST", "databases/postgresql", 201, data)["uuid"]
    bench.step = "Change the database description"
    bench.api("PATCH", "databases/" + uuid, 200, {"description": "Fixture description"})
    _once(bench, data["name"], "updated", resource_uuid=uuid)


def test_PRAE_05(bench):
    """Write one audit event when an environment is created."""
    environment, _ = _environment(bench)
    found = sum(row.get("resource_name") == environment for row in _events(bench, environment))
    check(found == 1, f"Expected one audit event for the new environment, got {found}")


def test_PRAE_06(bench):
    """Write no update event when a tag keeps its name."""
    tag, uuid = _tag(bench)
    bench.step = "Save the same tag name"
    bench.api("PATCH", "tags/" + uuid, 200, {"name": tag})
    check(_count(bench, tag, "updated", resource_uuid=uuid) == 0, "An unchanged tag was recorded as updated")


def test_PRAE_07(bench):
    """Write no update event when an environment keeps its name."""
    environment, route = _environment(bench)
    bench.step = "Save the same environment name"
    bench.api("PATCH", f"{route}/{environment}", 200, {"name": environment})
    check(not any("updated" in (row.get("action") or "") and row.get("resource_name") == environment
                  for row in _events(bench, environment)), "An unchanged environment was recorded as updated")


def test_PRAE_08(bench):
    """Treat an underscore in the audit search as a normal character."""
    base = name()
    wanted, other = base + "-a_b", base + "-aXb"
    for project in (wanted, other):
        bench.step = "Create a project"
        bench.api("POST", "projects", 201, {"name": project})
    found = {row.get("resource_name") for row in _events(bench, wanted)}
    check(wanted in found, "The search did not find the project with the underscore")
    check(other not in found, "The underscore in the search matched another character")


def test_PRAE_09(bench):
    """Write one audit event when a project is created."""
    project = name()
    bench.step = "Create a project"
    uuid = bench.api("POST", "projects", 201, {"name": project})["uuid"]
    _once(bench, project, "created", resource_uuid=uuid)


def test_PRAE_10(bench):
    """Write no update event when a project edit is refused."""
    project = name()
    bench.step = "Create a project"
    uuid = bench.api("POST", "projects", 201, {"name": project})["uuid"]
    bench.step = "Send a name that is too short"
    bench.api("PATCH", "projects/" + uuid, 422, {"name": "a"})
    check(_count(bench, project, "updated", resource_uuid=uuid) == 0, "A refused edit was recorded")
