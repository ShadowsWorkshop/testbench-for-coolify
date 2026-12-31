"""What stays on the server, or wrongly goes, when a resource is deleted."""
from ..bench import check, docker, wait
from ..deployment import create, deploy, wait_for_deployment
from ..running import host
from .test_compose_apps import COMPOSE, IMAGE, Repository, git_http, register  # noqa: F401
from .test_compose_apps import deploy as deploy_compose
from .test_compose_apps import part


def _volumes(app):
    return set(docker("volume", "ls", "--filter", "name=" + app, "--format", "{{.Name}}").splitlines())


def _networks(app):
    return docker("network", "ls", "--filter", f"name=^{app}$", "--format", "{{.Name}}").splitlines()


def test_PRLO_01(bench):
    """Remove the preview volume too when an application is deleted with its volumes."""
    host(bench)
    _, app, _, _ = create(bench)
    route = "applications/" + app
    bench.step = "Add a persistent volume"
    bench.api("POST", route + "/storages", 201, {"type": "persistent", "name": "data", "mount_path": "/probe"})
    deploy(bench, app)
    own = _volumes(app)
    check(len(own) == 1, "Expected one application volume")
    bench.step = "Open a Docker image preview"
    opened = bench.api("POST", route + "/previews", 201, {"pull_request_id": 7, "docker_tag": "1"})
    wait_for_deployment(bench, opened["deployment_uuid"])
    preview = _volumes(app) - own
    check(len(preview) == 1, "Expected one preview volume")
    bench.step = "Delete the application with its volumes"
    bench.api("DELETE", route + "?delete_volumes=true&docker_cleanup=false")
    wait(lambda: not own & _volumes(app), "the application volume to be removed", 120)
    wait(lambda: not preview & _volumes(app), "the preview volume to be removed", 45)


def test_PRLO_02(bench, git_http, tmp_path):
    """Keep the network of a Compose application when its removal is turned off."""
    repo = Repository(git_http, tmp_path / "checkout")
    repo.publish({COMPOSE: f"""services:
  web:
    image: {IMAGE}
    command: ["python", "-m", "http.server", "8080"]
    volumes:
      - data:/probe
volumes:
  data:
"""})
    app = register(bench, repo)
    deploy_compose(bench, app)
    part(bench, app)
    check(_networks(app) and _volumes(app), "Expected the network and the volume of the application")
    bench.step = "Delete the application and keep its networks"
    bench.api("DELETE", f"applications/{app}?delete_connected_networks=false&delete_volumes=true&docker_cleanup=false")
    # The volumes go after the containers are stopped, so the stop step is over at this point.
    wait(lambda: not _volumes(app), "the application volume to be removed", 120)
    check(_networks(app), "The network was removed although its removal was turned off")
