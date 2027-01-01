"""Check isolation when production and a preview run together."""

from time import monotonic

from ..bench import check, wait
from ..deployment import queue
from ..running import host, inspect
from .test_applications import _app
from .test_builds import docker_checked
from .test_mounts import _mount
from .test_running_releases import mounts, release_ids
from .test_running_variables import environment, save

TAG = "1.29.4-alpine"
PR = 1


def _fixture(bench):
    host(bench)
    return _app(bench, docker_registry_image_name="nginx", docker_registry_image_tag=TAG,
                ports_exposes="80").split("/")[1]


def _remaining(deadline, maximum):
    return max(0, min(maximum, deadline - monotonic()))


def _release(bench, app, deployment, deadline, pr=0):
    bench.step = "Wait for the requested release to deploy"

    def finished():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        check(status in ("queued", "pending", "in_progress", "finished"), "The requested release failed to deploy")
        return status == "finished"

    wait(finished, "the release to finish", _remaining(deadline, 45))

    def running():
        ids = release_ids(app, pr)
        if len(ids) == 1:
            row = inspect(ids[0])
            if row and row["State"]["Running"]:
                return row
        return None

    return wait(running, "the running container for this release", _remaining(deadline, 8))


def _preview(bench, app, deadline):
    bench.step = "Deploy preview 1 of the fixture"
    result = bench.api("POST", f"applications/{app}/previews", 201, {
        "pull_request_id": PR, "docker_tag": TAG, "instant_deploy": True,
    })
    return _release(bench, app, result["deployment_uuid"], deadline, PR)


def _write(row, path, text):
    docker_checked("Could not write the release marker", "exec", row["Id"],
                   "sh", "-c", 'printf %s "$1" > "$2"', "sh", text, path)


def _read(row, path):
    return docker_checked("The release could not read its marker", "exec", row["Id"], "cat", path)


def _exists_on_disk(path):
    return docker_checked("Could not check the mounted file on disk", "exec", "coolify",
                          "sh", "-c", 'if test -f "$1"; then echo present; fi', "sh", path) == "present"


def test_PRPF_76(bench):
    """Keep the live production file when preview cleanup uses the same path."""
    # Go: backend/internal/dockerconf/paths.go:131-136 adds the suffix in the production directory.
    # backend/internal/jobs/misc/delete_preview.go:118-125 deletes the computed path.
    # PHP: app/Models/LocalFileVolume.php:575-602 computes the same path;
    # app/Jobs/DeleteResourceJob.php:386-396 removes it.
    deadline = monotonic() + 94
    app = _fixture(bench)
    settings, saved = "/fixture/settings", "/fixture/saved"
    _mount(bench, app, settings, fs_path="./settings", content="main settings")
    _mount(bench, app, saved, fs_path="./settings-pr-1", content="main saved file")
    main = _release(bench, app, queue(bench, app), deadline)
    check(_read(main, settings) == "main settings" and _read(main, saved) == "main saved file",
          "Production did not start with the two different managed files")
    main_source = mounts(main)[saved]["Source"]
    check(_exists_on_disk(main_source), "The production file did not exist on the server before preview deployment")
    candidate = _preview(bench, app, deadline)
    preview_source = mounts(candidate)[saved]["Source"]
    check(_exists_on_disk(preview_source), "The preview did not start with its managed file")

    bench.step = "Delete preview 1 and wait for its own file to be removed"
    bench.api("DELETE", f"applications/{app}/previews/{PR}")
    wait(lambda: not release_ids(app, PR, all_states=True) and not _exists_on_disk(preview_source),
         "preview container and file cleanup", _remaining(deadline, 22))
    bench.step = "Verify that production is still running and its file remains on disk"
    current = inspect(main["Id"])
    check(current and current["State"]["Running"], "Deleting the preview removed or stopped production")
    check(_exists_on_disk(main_source), "Deleting preview 1 removed the production file named settings-pr-1")
    check(_read(main, saved) == "main saved file", "The production file changed after preview deletion")


def test_PRPF_77(bench):
    """Keep a preview write out of a production volume whose name ends in pr-1."""
    # Go: backend/internal/deploy/compose_file.go:299-319 suffixes each volume name independently.
    # PHP: app/Jobs/ApplicationDeploymentJob.php:6363-6396 does the same.
    deadline = monotonic() + 94
    app = _fixture(bench)
    for label, target in (("release-data", "/fixture-data"), ("release-data-pr-1", "/fixture-saved")):
        bench.api("POST", f"applications/{app}/storages", 201, {
            "type": "persistent", "name": label, "mount_path": target,
        })
    main = _release(bench, app, queue(bench, app), deadline)
    first, second = "/fixture-data/probe", "/fixture-saved/probe"
    bench.step = "Write separate production markers in the two volumes"
    _write(main, first, "first production volume")
    _write(main, second, "second production volume")
    check(_read(main, first) != _read(main, second), "Production did not have two independent volumes")

    candidate = _preview(bench, app, deadline)
    bench.step = "Write to the preview volume and verify both production files"
    _write(candidate, first, "preview only")
    check(_read(candidate, first) == "preview only", "The preview did not keep its own write")
    check(_read(main, first) == "first production volume", "The preview changed the first production volume")
    check(_read(main, second) == "second production volume",
          "Writing to the preview changed a file in production volume release-data-pr-1")


def test_PRPF_78(bench):
    """Expand a preview variable that refers to an inherited production value."""
    # Go: backend/internal/deploy/environment.go:210-227 writes preview values before inherited values.
    # PHP: app/Jobs/ApplicationDeploymentJob.php:3000-3013 emits the same order.
    deadline = monotonic() + 94
    app = _fixture(bench)
    route = f"applications/{app}"
    bench.api("PATCH", route, 200, {
        "use_production_values_in_previews": True, "is_pr_deployments_public_enabled": False,
    })
    base = "PRPF_PREVIEW_BASE"
    save(bench, route, base, "base")
    save(bench, route, "PRPF_RESULT", "${PRPF_PREVIEW_BASE}/main")
    rows = bench.api("GET", route + "/envs")
    for row in rows:
        if row.get("key") == base and row.get("is_preview"):
            bench.api("DELETE", route + "/envs/" + row["uuid"])
    rows = bench.api("GET", route + "/envs")
    check([row.get("is_preview") for row in rows if row.get("key") == base] == [False],
          "The base variable was not saved only for production")
    save(bench, route, "PRPF_RESULT", "${PRPF_PREVIEW_BASE}/candidate", method="PATCH", is_preview=True)

    main = _release(bench, app, queue(bench, app), deadline)
    check(environment(main).get("PRPF_RESULT") == "base/main",
          "The production variable did not expand in its own container")
    candidate = _preview(bench, app, deadline)
    bench.step = "Check that the preview expanded the inherited variable"
    values = environment(candidate)
    check(values.get(base) == "base", "The preview did not inherit the production base value")
    check(values.get("PRPF_RESULT") == "base/candidate",
          "The preview inherited the base variable but omitted it from the dependent value")
    current = inspect(main["Id"])
    check(current and current["State"]["Running"], "The production container stopped during preview deployment")
    check(environment(current).get("PRPF_RESULT") == "base/main",
          "The preview changed the running production variable")
