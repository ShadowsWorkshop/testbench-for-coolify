"""Compare the deploy gate, the running image and the image report on one host.

Use the report fixtures for the scan settings and results. Coolify runs the
deployments and the strict gate. The completed scans use the IDs of the
images in the runner's registry, so the gate can reuse them without Grype.
"""

import json
import signal
from contextlib import contextmanager
from typing import NamedTuple

import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import queue
from ..running import IMAGE, host
from . import test_compose_apps as compose
from . import test_image_reports as reports
from . import test_running_releases as releases
from .test_compose_apps import git_http  # noqa: F401 (runner Git fixture)
from .test_image_reports import quoted, row_id, sql


class Image(NamedTuple):
    ref: str
    image_id: str
    digest: str

    @property
    def tag(self):
        return self.ref.rsplit(":", 1)[1]


def _published(ref):
    docker("pull", ref)
    row = json.loads(docker("image", "inspect", ref))[0]
    prefix = ref.rsplit(":", 1)[0] + "@"
    digest = next((d[len(prefix):] for d in row["RepoDigests"] if d.startswith(prefix)), "")
    check(digest.startswith("sha256:"), "Control failed. Missing local registry digest")
    return Image(ref, row["Id"], digest)


@pytest.fixture(scope="module")
def images(instance):
    host(instance)
    reports.fixture_registry(instance)
    first = _published(IMAGE)
    tag = releases.image_tag(instance, distinct=True)
    second = _published(releases.REPOSITORY + ":" + tag)
    check(first.image_id != second.image_id, "Control failed. The two test releases have the same image ID")
    return first, second


@pytest.fixture(autouse=True)
def _minute(images):
    def expired(*_):
        raise CheckFailed("Actual: the deployment and report check did not finish in 60 seconds")

    previous = signal.signal(signal.SIGALRM, expired)
    try:
        signal.alarm(60)
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


@contextmanager
def _strict(bench, app):
    # Like PRIS-02, use the application policy row because the API cannot set it.
    owner = row_id("applications", app)
    sql(f"""INSERT INTO image_scan_policies (uuid, scope_type, scope_id, gate_mode, on_scan_error)
            VALUES ({quoted(name())}, {quoted(reports.APP)}, {owner}, 'strict', 'block')
            ON CONFLICT (scope_type, scope_id) DO UPDATE SET gate_mode='strict', on_scan_error='block'""")
    releases.save(bench, app, is_image_scan_enabled=True)
    with reports.reports_enabled(bench) as server:
        yield server


def _scan(bench, server, app, image, deployment=None):
    return reports.scan(bench, server, app, [], image=image.ref, image_id=image.image_id,
                        repo_digest=image.digest, deployment=deployment)


def _save_tag(bench, app, tag):
    releases.save(bench, app, docker_registry_image_tag=tag)
    check(bench.api("GET", f"applications/{app}").get("docker_registry_image_tag") == tag,
          "Actual: the saved image tag or digest differs from the requested one")


def _deploy(bench, app, image, *, restart=False, preview=False, truncated=False):
    if preview:
        reply = bench.api("POST", f"applications/{app}/previews", 200,
                          dict(pull_request_id=releases.PR, docker_tag=image.tag, instant_deploy=True))
        job = reply.get("deployment_uuid")
        check(job, "Actual: the existing preview was saved without a deployment")
    else:
        job = queue(bench, app, restart=restart)
    bench.step = "Wait for the release and verify the strict gate decision for this exact image"

    def ended():
        state = releases.status(bench, job)
        if state in ("queued", "pending", "in_progress"):
            return None
        return state if state in ("finished", "failed", "skipped", "cancelled") else "other"

    state = wait(ended, "the gate and deployment to finish", 35)
    raw = sql("SELECT COALESCE(CAST(scan_gate_result AS TEXT), 'null') FROM application_deployment_queues "
              f"WHERE deployment_uuid={quoted(job)}")
    result = json.loads(raw or "null") or {}
    same = result.get("image_id") == image.image_id
    strict = result.get("mode") == "strict"
    ran = result.get("scan_ran") is True
    blocked = result.get("blocked") is True
    error = result.get("error")
    reason = "none" if not error else "truncated" if error == "truncated" else "other"
    expected = ("failed", False, True, "truncated") if truncated else ("finished", True, False, "none")
    check(same and strict and (state, ran, blocked, reason) == expected,
          f"Actual: deployment {state}, strict gate {strict}, matching image {same}, "
          f"scan complete {ran}, blocked {blocked}, error {reason}")
    return job


def _live(bench, app, image, marker, *, previous=None, preview=False):
    row = releases.live_release(bench, app, releases.PR if preview else 0, previous=previous)
    check(row["Image"] == image.image_id, "Actual: Docker runs a different image from the requested release")
    releases.serves_in_container(bench, row, marker)
    return row["Id"]


def _report(bench, app, scan, job):
    # The finished flag is written just before the gate links the reused scan.
    # A rejected deployment must leave the link on the running release.
    bench.step = "Check which completed report Coolify links to the running release"
    expected = row_id("application_deployment_queues", job, "deployment_uuid")
    query = f"SELECT deployment_queue_id FROM image_scans WHERE uuid={quoted(scan)}"
    wait(lambda: sql(query) == str(expected), "the scan linked to the running deployment", 6)
    data, _ = reports.report(bench, app)
    security = data.get("security") or {}
    status, reason = security.get("status"), security.get("check_reason")
    if status not in ("ok", "check_needed", "not_checked"):
        status = "other" if status else "absent"
    if reason not in ("image_changed", "images_unchecked", "truncated", "stale", "db_outdated"):
        reason = "other" if reason else "none"
    return status, reason, reports.ids(data) == [scan]


def _expect_ok(report, action, *, control=False):
    status, reason, current = report
    prefix = "Control failed." if control else "Actual:"
    check(report == ("ok", "none", True),
          f"{prefix} {action}. The running image ID matches its completed scan. "
          f"Report {status}, reason {reason}, correct scan selected {current}")


def _control(bench, server, app, image, marker):
    scan = _scan(bench, server, app, image)
    job = _deploy(bench, app, image)
    container = _live(bench, app, image, marker)
    _expect_ok(_report(bench, app, scan, job), "Normal deployment by tag", control=True)
    return scan, job, container


def test_PRPJ_30(bench, images):
    """Keep the passed image report when pinning the running release by its own digest."""
    # DeploymentImageScan.php:342-347,806-811 and deploy/scan_gate.go:162,499
    # reuse the scan by ID but leave the tag in image_ref. ResourceScans.php:763-764
    # and vulnerabilities/image.go:113-114 compare it with the configured digest.
    first, _ = images
    app, marker = releases.prepare(bench)
    with _strict(bench, app) as server:
        scan, _, previous = _control(bench, server, app, first, marker)
        _save_tag(bench, app, first.digest.replace(":", "-", 1))
        job = _deploy(bench, app, first)
        _live(bench, app, first, marker, previous=previous)
        _expect_ok(_report(bench, app, scan, job), "The same image passed by tag and by digest")


def test_PRPJ_31(bench, images):
    """Show the passed report when releasing a preview image under its production tag."""
    # A preview has its own scan until the release reuses it. Both tags name
    # exactly the same image. ResourceScans.php:767 and vulnerabilities/image.go:116
    # compare the production tag with the tag saved by the preview.
    first, candidate = images
    app, marker = releases.prepare(bench)
    releases.save(bench, app, is_image_scan_enabled=False)
    preview_marker = name()
    bench.api("PATCH", f"applications/{app}/envs", 201, dict(
        key="TEST_MARKER", value=preview_marker, is_preview=True, is_runtime=True, is_buildtime=False))
    preview = releases.preview(bench, app, candidate.tag)["deployment_uuid"]
    releases.completed(bench, preview)
    old_preview = _live(bench, app, candidate, "release-two-" + preview_marker, preview=True)
    tag = name()
    ref = releases.REPOSITORY + ":" + tag
    docker("tag", candidate.ref, ref)
    docker("push", ref)
    check(_published(ref).image_id == candidate.image_id, "Control failed. Publishing changed the preview image")
    with _strict(bench, app) as server:
        scan = _scan(bench, server, app, candidate, preview)
        original, main_job, previous = _control(bench, server, app, first, marker)
        _deploy(bench, app, candidate, preview=True)
        _live(bench, app, candidate, "release-two-" + preview_marker, previous=old_preview, preview=True)
        _expect_ok(_report(bench, app, original, main_job), "Preview left the production report intact", control=True)
        _save_tag(bench, app, tag)
        job = _deploy(bench, app, candidate)
        _live(bench, app, candidate, "release-two-" + marker, previous=previous)
        _expect_ok(_report(bench, app, scan, job), "The same image passed in preview and production")


def test_PRPJ_32(bench, images):
    """Keep the running image report when the gate rejects an incomplete scan of the next release."""
    # SecurityGate.php:47-61 and vulnerabilities/gate.go:274-293 block this update.
    # ResourceScans.php:585,675-686 and vulnerabilities/load.go:391-392 compare
    # the old report with the saved tag even though the new release never ran.
    first, second = images
    app, marker = releases.prepare(bench)
    with _strict(bench, app) as server:
        scan, job, container = _control(bench, server, app, first, marker)
        candidate = _scan(bench, server, app, second)
        summary = json.dumps({"truncated": True})
        sql(f"UPDATE image_scans SET summary={quoted(summary)} WHERE uuid={quoted(candidate)}")
        _save_tag(bench, app, second.tag)
        _deploy(bench, app, second, truncated=True)
        check(_live(bench, app, first, marker) == container,
              "Actual: the gate refused the update but the running container changed")
        rejected = _report(bench, app, scan, job)
        # Undo only the edit. No container or scan changes in this control.
        _save_tag(bench, app, first.tag)
        check(_live(bench, app, first, marker) == container, "Control failed. Undoing the edit replaced the site")
        _expect_ok(_report(bench, app, scan, job), "Restored the saved tag without deploying", control=True)
        _expect_ok(rejected, "Gate blocked the incomplete scan. Restoring the tag alone gave OK on the same container")


def test_PRPJ_33(bench, images):
    """Show the same passed report after restarting a rollback and deploying that release by tag."""
    # A rollback deliberately keeps the newer tag in the settings. A restart
    # keeps the older image (ApplicationDeploymentJob.php:958-960, deploy/packs.go:106-107).
    # The report reads the settings (ResourceScans.php:682, vulnerabilities/load.go:392).
    first, second = images
    app, marker = releases.prepare(bench)
    # Create the release history before opting into scanning. A rollback itself
    # normally queues a background scan, so compare Restart and Deploy afterwards.
    releases.save(bench, app, is_image_scan_enabled=False)
    original = releases.deploy_release(bench, app)
    _save_tag(bench, app, second.tag)
    current, current_job = reports.deploy(bench, app, previous=original["Id"])
    check(current["Image"] == second.image_id, "Control failed. The second release did not run")
    rollback = bench.api("POST", f"applications/{app}/rollback", 200, {"commit": first.tag})["deployment_uuid"]
    releases.completed(bench, rollback)
    old = _live(bench, app, first, marker, previous=current["Id"])
    with _strict(bench, app) as server:
        _scan(bench, server, app, second, current_job)
        scan = _scan(bench, server, app, first, rollback)
        restarted = _deploy(bench, app, first, restart=True)
        running = _live(bench, app, first, marker, previous=old)
        after_restart = _report(bench, app, scan, restarted)

        # Change only the saved tag to match what is already running.
        _save_tag(bench, app, first.tag)
        normal = _deploy(bench, app, first)
        _live(bench, app, first, marker, previous=running)
        _expect_ok(_report(bench, app, scan, normal), "Normal deployment of the rollback image", control=True)
        _expect_ok(after_restart, "Restart and Deploy passed for the same image. Only Deploy showed OK")


def test_PRPJ_34(bench, images, git_http, tmp_path):
    """Keep a Compose image checked after switching to a mirror of the same build."""
    # The gate checks the new name, then links the existing scan by image ID.
    # ResourceScans.php:207-211 and vulnerabilities/load.go:490-516 count
    # unchecked Compose images by repository name instead.
    first, _ = images
    mirror = "localhost:5000/" + name() + ":1"
    docker("tag", first.ref, mirror)
    docker("push", mirror)
    check(_published(mirror).image_id == first.image_id, "Control failed. The mirror changed the image ID")
    repo = compose.Repository(git_http, tmp_path / "source")

    def publish(ref):
        repo.publish({compose.COMPOSE: "services:\n" + compose.web().replace(compose.IMAGE, ref)})

    publish(first.ref)
    app = compose.register(bench, repo)
    with _strict(bench, app) as server:
        scan = _scan(bench, server, app, first)
        for ref in (first.ref, mirror):
            if ref == mirror:
                publish(mirror)
            job = _deploy(bench, app, first)
            container = compose.part(bench, app)
            check(container["Image"] == first.image_id and container["Config"]["Image"] == ref,
                  "Actual: the Compose service did not start the requested copy of the image")
            _expect_ok(_report(bench, app, scan, job),
                       "Compose passed using the original repository" if ref == first.ref else
                       "Compose passed using the mirror of the original image", control=ref == first.ref)
