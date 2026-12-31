import subprocess

from ..bench import check, docker, name, wait
from ..deployment import DOCKERFILE, create, encoded, queue, set_marker
from ..running import IMAGE, host, inspect, serves


REPOSITORY = IMAGE.rsplit(":", 1)[0]
DATA = "/release-data"
LABEL = "com.example.release"
PR = 51


def save(bench, app, **fields):
    bench.step = "Save the release settings"
    bench.api("PATCH", "applications/" + app, 200, fields)


def prepare(bench, **options):
    host(bench)
    _, app, _, marker = create(bench, **options)
    save(bench, app, ports_exposes="8080", health_check_enabled=True,
         health_check_host="127.0.0.1", health_check_port="8080", health_check_path="/",
         health_check_interval=1, health_check_timeout=3, health_check_retries=30,
         health_check_start_period=0)
    return app, marker


def mounts(container):
    return {row["Destination"]: row for row in container["Mounts"]}


def request_release(bench, app, **fields):
    bench.step = "Request an application deployment"
    rows = bench.api("POST", "deploy", 200, {"uuid": app, **fields})["deployments"]
    check(len(rows) == 1 and rows[0].get("resource_uuid") == app,
          "The deploy request did not identify the application")
    uuid = rows[0].get("deployment_uuid")
    check(uuid, "The deploy request returned no deployment UUID")
    return uuid


def status(bench, uuid):
    row = bench.api("GET", "deployments/" + uuid)
    check(row.get("deployment_uuid") == uuid, "The API returned a different deployment")
    return row.get("status")


def completed(bench, uuid):
    bench.step = "Wait for the deployment to finish"

    def finished():
        state = status(bench, uuid)
        check(state in ("queued", "in_progress", "finished"), "The deployment did not succeed")
        return state == "finished"

    wait(finished, "a finished deployment", 150)


def release_ids(app, pr=0, *, all_states=False):
    args = ["ps", "--filter", f"label=coolify.applicationUuid={app}",
            "--filter", f"label=coolify.pullRequestId={pr}", "--format", "{{.ID}}"]
    if all_states:
        args.append("--all")
    return docker(*args).splitlines()


def live_release(bench, app, pr=0, previous=None):
    bench.step = "Find the running container for the release"

    def probe():
        ids = release_ids(app, pr)
        if len(ids) == 1:
            row = inspect(ids[0])
            if row and row["State"]["Running"] and row["Id"] != previous:
                return row
        return None

    return wait(probe, "one running release container", 60)


def deploy_release(bench, app, previous=None):
    completed(bench, queue(bench, app))
    return live_release(bench, app, previous=previous)


def in_container(container, *command):
    try:
        return docker("exec", container["Id"], *command)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def serves_in_container(bench, container, expected, path="/"):
    bench.step = "Check the HTTP reply from this release"
    code = ("import sys, urllib.request; "
            "print(urllib.request.urlopen('http://127.0.0.1:8080' + sys.argv[1], timeout=2)"
            ".read().decode(), end='')")
    wait(lambda: in_container(container, "python", "-c", code, path) == expected,
         "the expected HTTP reply", 45)


def image_tag(bench, *, distinct=False, push=True):
    bench.step = "Prepare a version of the fixture image"
    tag = name()
    reference = REPOSITORY + ":" + tag
    if distinct:
        docker("build", "--build-arg", "FIXTURE_PREFIX=release-two-", "-f", "fixtures/Dockerfile",
               "-t", reference, "fixtures")
    else:
        docker("tag", IMAGE, reference)
    if push:
        docker("push", reference)
    return tag


def rollback_images(bench, app, current):
    bench.step = "Read the available rollback images"
    row = bench.api("GET", f"applications/{app}/rollback-images")
    check(row.get("current") == current, "The rollback list does not identify the running tag")
    images = {item["tag"]: item for item in row["images"]}
    check(images.get(current, {}).get("is_current") is True, "The running tag is not marked current")
    return images


def storage(bench, app):
    bench.step = "Add a persistent volume to the application"
    return bench.api("POST", f"applications/{app}/storages", 201,
                     dict(type="persistent", name="release-data", mount_path=DATA))["uuid"]


def preview(bench, app, tag, *, start=True):
    bench.step = "Open a Docker image preview"
    return bench.api("POST", f"applications/{app}/previews", 201,
                     dict(pull_request_id=PR, docker_tag=tag, instant_deploy=start))


def wait_running_status(bench, app):
    bench.step = "Wait for the application API to show a running status"
    wait(lambda: bench.api("GET", "applications/" + app)["status"].startswith("running"),
         "running application status", 90)


def test_PRRL_01(bench):
    """Roll back to the chosen image with current settings and deploy the saved tag next."""
    tag = image_tag(bench, distinct=True)
    app, original = prepare(bench)
    first = deploy_release(bench, app)
    serves_in_container(bench, first, original)
    bench.step = "Set the next release variable"
    marker = name()
    set_marker(bench, app, marker)
    save(bench, app, docker_registry_image_tag=tag)
    second = deploy_release(bench, app, first["Id"])
    serves_in_container(bench, second, "release-two-" + marker)
    images = rollback_images(bench, app, tag)
    check(images.get("1", {}).get("is_current") is False, "The old tag is missing or marked current")

    bench.step = "Save a runtime value that no release has used"
    marker = name()
    set_marker(bench, app, marker)
    save(bench, app, stop_grace_period=27)
    bench.step = "Roll back to the old image"
    result = bench.api("POST", f"applications/{app}/rollback", 200, {"commit": "1"})
    completed(bench, result["deployment_uuid"])
    rolled_back = live_release(bench, app, previous=second["Id"])
    bench.step = "Check the selected image and current settings"
    check(rolled_back["Image"] == first["Image"], "Rollback did not start the chosen image")
    check(rolled_back["Config"].get("StopTimeout") == 27, "Rollback lost the saved stop grace period")
    serves_in_container(bench, rolled_back, marker)
    rollback_images(bench, app, "1")

    final = deploy_release(bench, app, rolled_back["Id"])
    bench.step = "Check that a normal deployment uses the saved tag"
    check(final["Image"] == second["Image"], "A normal deployment kept the rollback image")
    serves_in_container(bench, final, "release-two-" + marker)


def test_PRRL_02(bench):
    """Reject a removed local rollback tag and keep serving the current release."""
    app, marker = prepare(bench)
    old = deploy_release(bench, app)
    tag = image_tag(bench, push=False)
    check(rollback_images(bench, app, "1").get(tag, {}).get("source") == "local",
          "The local rollback image is missing")
    bench.step = "Remove the local-only image tag"
    docker("image", "rm", REPOSITORY + ":" + tag)
    check(tag not in rollback_images(bench, app, "1"), "The removed image is still listed")
    bench.step = "Request rollback to the removed tag"
    bench.api("POST", f"applications/{app}/rollback", 422, {"commit": tag})
    check(live_release(bench, app)["Id"] == old["Id"], "Rejected rollback replaced the container")
    serves_in_container(bench, old, marker)


def test_PRRL_03(bench):
    """Use separate preview variables and volumes and delete only the preview."""
    app, main_marker = prepare(bench)
    storage(bench, app)
    save(bench, app, is_container_label_readonly_enabled=False, custom_labels=encoded(LABEL + "=shared"))
    main = deploy_release(bench, app)
    tag = image_tag(bench)
    preview_marker = name()
    bench.step = "Set the preview value for the same runtime variable"
    bench.api("PATCH", f"applications/{app}/envs", 201, dict(
        key="TEST_MARKER", value=preview_marker, is_preview=True, is_runtime=True, is_buildtime=False))
    opened = preview(bench, app, tag)
    completed(bench, opened["deployment_uuid"])
    candidate = live_release(bench, app, PR)
    bench.step = "Check the preview image, labels and volume"
    check(candidate["Id"] != main["Id"], "The preview reused the production container")
    check(candidate["Config"]["Image"] == REPOSITORY + ":" + tag, "The preview used the wrong tag")
    for container, pr in ((main, 0), (candidate, PR)):
        labels = container["Config"]["Labels"]
        check(labels.get("coolify.applicationUuid") == app and labels.get("coolify.pullRequestId") == str(pr),
              "The release labels do not identify its application and pull request")
        check(labels.get(LABEL) == "shared", "The release is missing its custom label")
    main_volume = mounts(main).get(DATA, {}).get("Name")
    preview_volume = mounts(candidate).get(DATA, {}).get("Name")
    check(main_volume and preview_volume and main_volume != preview_volume,
          "The preview and production volumes are missing or shared")
    serves_in_container(bench, main, main_marker)
    serves_in_container(bench, candidate, preview_marker)

    bench.step = "List and delete the preview"
    route = f"applications/{app}/previews"
    rows = bench.api("GET", route)
    check(any(row.get("uuid") == opened["preview"]["uuid"] for row in rows), "The preview is missing from the list")
    bench.api("DELETE", f"{route}/{PR}")
    wait(lambda: not release_ids(app, PR, all_states=True), "preview container removal", 60)
    bench.api("GET", f"{route}/{PR}", 404)
    check(live_release(bench, app)["Id"] == main["Id"], "Preview deletion replaced the production container")
    serves_in_container(bench, main, main_marker)


def test_PRRL_04(bench):
    """Keep the preview running through a production deployment and stop."""
    app, marker = prepare(bench)
    main = deploy_release(bench, app)
    tag = image_tag(bench)
    preview(bench, app, tag, start=False)
    completed(bench, request_release(bench, app, pull_request_id=PR))
    candidate = live_release(bench, app, PR)
    bench.step = "Check the tag selected by the deploy endpoint"
    check(candidate["Config"]["Image"] == REPOSITORY + ":" + tag, "Deploy did not reuse the saved preview tag")
    serves_in_container(bench, candidate, marker)
    deploy_release(bench, app, main["Id"])
    check(live_release(bench, app, PR)["Id"] == candidate["Id"], "Production deployment replaced the preview")
    wait_running_status(bench, app)
    bench.step = "Stop the production application"
    bench.api("POST", f"applications/{app}/stop", 200, {})
    wait(lambda: not release_ids(app), "production container stop", 60)
    bench.step = "Check the preview after the production stop"
    check(live_release(bench, app, PR)["Id"] == candidate["Id"], "Production stop replaced the preview")
    serves_in_container(bench, candidate, marker)


# Only the armed container blocks. The hook also releases itself if the test fails.
GATE = ("if test -e /tmp/prrl-arm; then touch /tmp/prrl-entered; "
        "timeout 100 sh -c 'until test -e /tmp/prrl-release; do sleep 1; done'; fi")


def arm_release(bench, app, old):
    save(bench, app, pre_deployment_command=GATE)
    bench.step = "Arm the hook in the current container"
    check(in_container(old, "touch", "/tmp/prrl-arm") == "", "Could not arm the deployment hook")


def held_release(bench, app, old):
    uuid = request_release(bench, app)
    bench.step = "Wait for the deployment to enter its pre-deployment hook"
    wait(lambda: in_container(old, "test", "-e", "/tmp/prrl-entered") == "",
         "the active release hook", 60)
    check(status(bench, uuid) == "in_progress", "The held deployment is not in progress")
    return uuid


def deployment_states(bench, app):
    bench.step = "Read the application deployment history"
    result = bench.api("GET", f"deployments/applications/{app}")
    return {row["deployment_uuid"]: row["status"] for row in result["deployments"]}


def cancel(bench, uuid):
    bench.step = "Cancel the deployment and read its final API state"
    bench.api("POST", f"deployments/{uuid}/cancel", 200, {})
    check(status(bench, uuid) == "cancelled-by-user", "The API did not record the cancellation")


def test_PRRL_05(bench):
    """Reuse the active deployment for an identical request and queue a forced request."""
    app, marker = prepare(bench)
    old = deploy_release(bench, app)
    arm_release(bench, app, old)
    try:
        first = held_release(bench, app, old)
        check(request_release(bench, app) == first, "An identical request created a second deployment")
        second = request_release(bench, app, force=True)
        check(second != first and status(bench, second) == "queued",
              "The forced deployment did not wait behind the active release")
    finally:
        in_container(old, "touch", "/tmp/prrl-release")
    completed(bench, first)
    completed(bench, second)
    states = deployment_states(bench, app)
    check(states.get(first) == states.get(second) == "finished", "Deployment history lacks both finished releases")
    serves_in_container(bench, live_release(bench, app, previous=old["Id"]), marker)


def test_PRRL_06(bench):
    """Cancel a queued release while the active release finishes."""
    app, marker = prepare(bench)
    old = deploy_release(bench, app)
    arm_release(bench, app, old)
    try:
        first = held_release(bench, app, old)
        second = request_release(bench, app, force=True)
        check(second != first and status(bench, second) == "queued", "The second deployment was not queued")
        cancel(bench, second)
        check(status(bench, first) == "in_progress", "Cancelling the queued job changed the active job")
    finally:
        in_container(old, "touch", "/tmp/prrl-release")
    completed(bench, first)
    serves_in_container(bench, live_release(bench, app, previous=old["Id"]), marker)
    states = deployment_states(bench, app)
    check(states.get(first) == "finished" and states.get(second) == "cancelled-by-user",
          "Deployment history lost the queued cancellation")


def test_PRRL_07(bench):
    """Cancel an active release and let the next queued release take over."""
    app, marker = prepare(bench)
    old = deploy_release(bench, app)
    arm_release(bench, app, old)
    try:
        first = held_release(bench, app, old)
        second = request_release(bench, app, force=True)
        check(second != first and status(bench, second) == "queued", "The successor did not queue")
        bench.step = "Disarm the hook for the queued release"
        check(in_container(old, "rm", "/tmp/prrl-arm") == "", "Could not disarm the deployment hook")
        cancel(bench, first)
    finally:
        in_container(old, "touch", "/tmp/prrl-release")
    completed(bench, second)
    serves_in_container(bench, live_release(bench, app, previous=old["Id"]), marker)
    states = deployment_states(bench, app)
    check(states.get(first) == "cancelled-by-user" and states.get(second) == "finished",
          "Deployment history lost the active cancellation or its successor")


def test_PRRL_08(bench):
    """Rebuild an image without cache and restart the resulting image without a build."""
    dockerfile = DOCKERFILE + '\nRUN python -c "import uuid; open(\'/built-release\', \'w\').write(uuid.uuid4().hex)"\n'
    app, marker = prepare(bench, dockerfile=dockerfile)
    first = deploy_release(bench, app)
    bench.step = "Read the file generated by the first image build"
    first_stamp = in_container(first, "cat", "/built-release")
    check(first_stamp, "The first image did not contain its build marker")
    completed(bench, request_release(bench, app, force=True))
    forced = live_release(bench, app, previous=first["Id"])
    bench.step = "Check that the forced build ran the Dockerfile step again"
    forced_stamp = in_container(forced, "cat", "/built-release")
    check(forced_stamp and forced_stamp != first_stamp and forced["Image"] != first["Image"],
          "The forced release reused the first build")
    wait_running_status(bench, app)
    completed(bench, queue(bench, app, restart=True))
    restarted = live_release(bench, app)
    bench.step = "Check that restart kept the forced build"
    check(restarted["State"]["StartedAt"] != forced["State"]["StartedAt"], "The container did not restart")
    check(restarted["Image"] == forced["Image"] and in_container(restarted, "cat", "/built-release") == forced_stamp,
          "Restart did not reuse the running release image")
    serves_in_container(bench, restarted, marker)


def test_PRRL_09(bench):
    """Apply and clear a custom Docker entrypoint and hostname."""
    app, marker = prepare(bench)
    hostname = name()
    save(bench, app, custom_docker_run_options=(
        '--entrypoint "python -m http.server 8080 --directory /etc" --hostname ' + hostname))
    custom = deploy_release(bench, app)
    bench.step = "Read the custom entrypoint and hostname"
    check(custom["Config"]["Entrypoint"] == ["python", "-m", "http.server", "8080", "--directory", "/etc"],
          "The container did not receive the custom entrypoint")
    check(custom["Config"]["Hostname"] == hostname, "The container did not receive the custom hostname")
    serves_in_container(bench, custom, hostname, "/hostname")
    save(bench, app, custom_docker_run_options=None)
    default = deploy_release(bench, app, custom["Id"])
    bench.step = "Check that the custom entrypoint and hostname are gone"
    check(not default["Config"]["Entrypoint"], "The cleared entrypoint is still set")
    check(default["Config"]["Hostname"] != hostname, "The cleared hostname is still set")
    serves_in_container(bench, default, marker)


def test_PRRL_10(bench):
    """Run deployment hooks on the old and new containers and clear both hooks."""
    app, original = prepare(bench)
    storage(bench, app)
    old = deploy_release(bench, app)
    bench.step = "Give the next release a different runtime value"
    marker = name()
    set_marker(bench, app, marker)
    save(bench, app, pre_deployment_command=f"printenv TEST_MARKER > {DATA}/before",
         post_deployment_command=f"printenv TEST_MARKER > {DATA}/after")
    hooked = deploy_release(bench, app, old["Id"])
    bench.step = "Read the deployment hook files on the shared volume"
    check(in_container(hooked, "cat", DATA + "/before") == original, "The pre-deployment hook did not see the old release")
    wait(lambda: in_container(hooked, "cat", DATA + "/after") == marker,
         "the post-deployment hook from the new release", 45)

    bench.step = "Remove both hook files before the next deployment"
    check(in_container(hooked, "rm", DATA + "/before", DATA + "/after") == "", "Could not remove the hook files")
    save(bench, app, pre_deployment_command=None, post_deployment_command=None)
    uuid = queue(bench, app)
    completed(bench, uuid)
    default = live_release(bench, app, previous=hooked["Id"])
    serves_in_container(bench, default, marker)
    bench.step = "Check the volume after the release helper finishes"

    def helper_stopped():
        helper = inspect(uuid)
        return helper is None or not helper["State"]["Running"]

    wait(helper_stopped, "deployment helper stop", 45)
    check(in_container(default, "sh", "-c", f"test ! -e {DATA}/before && test ! -e {DATA}/after") == "",
          "A cleared deployment hook still wrote its file")


def test_PRRL_11(bench):
    """Apply and clear a custom label and the container stop grace period."""
    app, _ = prepare(bench)
    save(bench, app, is_container_label_readonly_enabled=False,
         custom_labels=encoded(LABEL + "=enabled"), stop_grace_period=23)
    custom = deploy_release(bench, app)
    bench.step = "Read the applied label and stop timeout"
    check(custom["Config"]["Labels"].get(LABEL) == "enabled", "The custom label is missing")
    check(custom["Config"].get("StopTimeout") == 23, "The custom stop grace period is missing")
    save(bench, app, custom_labels=encoded("\n"), stop_grace_period=None)
    default = deploy_release(bench, app, custom["Id"])
    bench.step = "Check that the label and timeout no longer use their custom values"
    check(LABEL not in default["Config"]["Labels"], "The cleared custom label is still set")
    check(default["Config"].get("StopTimeout") in (None, 10), "Docker did not restore the default stop timeout")


def test_PRRL_12(bench):
    """Remove the port binding, custom container name and volume from the next release."""
    app, marker = prepare(bench)
    prefix = name()
    volume = storage(bench, app)
    save(bench, app, ports_mappings="127.0.0.1:18450:8080", custom_container_name_prefix=prefix)
    custom = deploy_release(bench, app)
    bench.step = "Check the custom container name and volume mount"
    check(custom["Name"].startswith("/" + prefix + "-"), "The container did not use the custom prefix")
    check(mounts(custom).get(DATA, {}).get("Type") == "volume", "The persistent volume is missing")
    serves(bench, 18450, marker)
    bench.step = "Remove the storage from the application"
    bench.api("DELETE", f"applications/{app}/storages/{volume}")
    save(bench, app, ports_mappings=None, custom_container_name_prefix=None)
    default = deploy_release(bench, app, custom["Id"])
    bench.step = "Check the port bindings, container name and mounts after redeploy"
    check(default["Name"].startswith("/" + app + "-"), "The cleared name prefix is still in use")
    check(not default["HostConfig"]["PortBindings"], "The cleared port mapping is still published")
    check(DATA not in mounts(default), "The deleted persistent storage is still mounted")
    serves_in_container(bench, default, marker)
