from playwright.sync_api import expect

from .bench import check, docker, name, wait
from .deployment import (containers, create, deploy, remove, response_at, set_marker,
                         verify, wait_for_deployment)


def test_APP_05(bench):
    project, app, _, marker = create(bench)
    route = "applications/" + app

    def running(expected):
        endpoint = verify(bench, app, expected)
        bench.step = "Wait for Coolify to report the application running"
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running status", 90)
        return endpoint

    deploy(bench, app)
    running(marker)
    bench.step = "Change only the configured Docker image tag"
    bench.api("PATCH", route, 200, {"docker_registry_image_tag": "2"})
    deploy(bench, app)
    running("v2-" + marker)

    bench.step = "Roll back from tag 2 to the previous image"
    choices = bench.api("GET", route + "/rollback-images")
    check(choices["current"] == "2" and any(i["tag"] == "1" for i in choices["images"]),
          "Rollback list did not identify the current and previous images")
    rollback = bench.api("POST", route + "/rollback", 200, {"commit": "1"})
    row = wait_for_deployment(bench, rollback["deployment_uuid"])
    check(row["rollback"] and row["commit"] == "1", "Wrong rollback revision in history")
    running(marker)

    # Restart reuses the running revision. A fresh start uses the configured image.
    previous = docker("inspect", "-f", "{{.State.StartedAt}}", containers(app)[0])
    restarted = deploy(bench, app, restart=True)
    check(restarted["restart_only"] and restarted["commit"] == "1",
          "Restart did not select the rolled-back image")
    endpoint = running(marker)
    check(docker("inspect", "-f", "{{.State.StartedAt}}", containers(app)[0]) != previous,
          "Restart did not start a new process")
    bench.step = "Stop the rolled-back application and check its endpoint"
    bench.api("POST", route + "/stop", 200, {})
    wait(lambda: not containers(app) and response_at(endpoint) is None, "stopped HTTP workload", 90)
    wait(lambda: bench.api("GET", route)["status"].startswith(("exited", "stopped")),
         "stopped application status", 90)
    bench.step = "Start the configured image after stopping the rollback"
    started = bench.api("POST", route + "/start", 200, {})
    wait_for_deployment(bench, started["deployment_uuid"])
    remove(bench, project, app, running("v2-" + marker))


def test_INF_03(bench, page):
    project, app, url, marker = create(bench)
    bench.step = "Add a named persistent volume"
    path = "/bench-data"
    storage = bench.api("POST", f"applications/{app}/storages", 201,
                        {"type": "persistent", "name": name(), "mount_path": path})
    check(storage["mount_path"] == path, "Incorrect volume destination in API")

    def mounted_container():
        container, = containers(app)
        volume = docker("inspect", "-f", '{{range .Mounts}}{{if eq .Destination "/bench-data"}}'
                        '{{.Type}} {{.Name}}{{end}}{{end}}', container)
        check(volume == "volume " + storage["name"], "Named volume missing at the configured path")
        return container

    deploy(bench, app)
    verify(bench, app, marker)
    bench.step = "Write an independent marker into the mounted volume"
    first = mounted_container()
    saved = name()
    docker("exec", first, "sh", "-ec", 'echo "$1" > /bench-data/marker', "sh", saved)
    updated = name()
    set_marker(bench, app, updated)
    deploy(bench, app)
    endpoint = verify(bench, app, updated)
    bench.step = "Read the saved marker in the replacement container"
    second = mounted_container()
    check(first != second, "Redeployment did not replace the original container")
    check(docker("exec", second, "cat", path + "/marker") == saved, "Volume marker changed")
    bench.step = "Check the volume destination in Persistent Storage"
    page.goto(url + "/persistent-storage")
    field = page.get_by_role("main").get_by_placeholder("/path/in/container", exact=True)
    expect(field.filter(visible=True)).to_have_value(path)
    remove(bench, project, app, endpoint)
