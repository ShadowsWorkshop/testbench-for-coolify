import subprocess

from ..bench import check, docker, name, wait
from ..deployment import containers, deploy
from ..running import host

BASE = "localhost:5000/testbench:1"


def _push(repository, tag, prefix=""):
    """Push the fixture, optionally changed by a marker prefix, to an own repository."""
    reference = f"{repository}:{tag}"
    subprocess.run(["docker", "build", "-q", "-t", reference, "-"], check=True, capture_output=True,
                   input=f"FROM {BASE}\nENV FIXTURE_PREFIX={prefix}\n".encode())
    docker("push", reference)
    return reference


def _create(bench, image, tag=None, status=201):
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    data = dict(project_uuid=project, environment_uuid=env, server_uuid=host(bench), name=name(),
                autogenerate_domain=False, ports_exposes="8080", docker_registry_image_name=image)
    if tag:
        data["docker_registry_image_tag"] = tag
    bench.step = "Create the Docker image application"
    return bench.api("POST", "applications/dockerimage", status, data)


def _marker(bench, app):
    value = name()
    bench.api("POST", f"applications/{app}/envs", 201,
              dict(key="TEST_MARKER", value=value, is_runtime=True, is_buildtime=False))
    return value


def _serves(bench, app, text):
    bench.step = "Check the content of the running container"

    def matched():
        rows = containers(app)
        if len(rows) != 1:
            return False
        read = subprocess.run(["docker", "exec", rows[0], "cat", "/tmp/index.html"], capture_output=True, text=True)
        return read.returncode == 0 and read.stdout == text

    wait(matched, "one container with the expected image", 60)


def test_PRIM_01(bench):
    """List only usable rollback tags after a moved image tag was deployed again."""
    repository = "localhost:5000/" + name()
    _push(repository, "live")
    app = _create(bench, repository, "live")["uuid"]
    marker = _marker(bench, app)
    deploy(bench, app)
    _serves(bench, app, marker)
    bench.step = "Move the tag to a new image"
    _push(repository, "live", "new-")
    deploy(bench, app)
    _serves(bench, app, "new-" + marker)
    bench.step = "Read the rollback images"
    images = bench.api("GET", f"applications/{app}/rollback-images")["images"]
    check(any(row["tag"] == "live" for row in images), "The deployed tag is not a rollback image")
    check(all(row["tag"] != "<none>" for row in images), "The rollback list offers an image without a tag")


def test_PRIM_02(bench):
    """Deploy a new tag on an application that was created with an image digest."""
    repository = "localhost:5000/" + name()
    _push(repository, "one")
    rows = docker("image", "inspect", "-f", "{{range .RepoDigests}}{{println .}}{{end}}",
                  repository + ":one").split()
    digest = next(row for row in rows if row.startswith(repository + "@"))
    _push(repository, "two", "two-")
    app = _create(bench, digest)["uuid"]
    marker = _marker(bench, app)
    deploy(bench, app)
    _serves(bench, app, marker)
    bench.step = "Change only the image tag"
    bench.api("PATCH", f"applications/{app}", 200, {"docker_registry_image_tag": "two"})
    deploy(bench, app)
    _serves(bench, app, "two-" + marker)


def test_PRIM_03(bench):
    """Store a usable tag when the image name and the tag field both name a tag."""
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    bench.step = "Send a tag in the image name and in the tag field"
    reply = bench.http.request("POST", "applications/dockerimage", json=dict(
        project_uuid=project, environment_uuid=env, server_uuid=host(bench), name=name(),
        autogenerate_domain=False, ports_exposes="8080",
        docker_registry_image_name=BASE, docker_registry_image_tag="1"))
    check(reply.status_code in (201, 422), "The request with two tags has an unexpected status")
    if reply.status_code == 201:
        stored = bench.api("GET", f"applications/{reply.json()['uuid']}")["docker_registry_image_tag"]
        check(":" not in stored, "The stored image tag contains a second tag")
