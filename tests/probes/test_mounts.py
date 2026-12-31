"""Check API-managed bind mounts in deployed fixture containers."""
import hashlib
import subprocess
from pathlib import PurePosixPath

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import create, queue
from ..running import host, inspect


def _application(bench):
    host(bench)
    _, app, _, _ = create(bench)
    return app


def _storages(app):
    return f"applications/{app}/storages"


def _mount(bench, app, target, **fields):
    bench.step = "Create the managed mount"
    return bench.api("POST", _storages(app), 201, dict(type="file", mount_path=target, **fields))["uuid"]


def _update(bench, app, storage, **fields):
    bench.step = "Save the mounted file settings"
    bench.api("PATCH", _storages(app), 200, dict(type="file", uuid=storage, **fields))


def _release(bench, app, deployment, *, preview=0, previous=None):
    bench.step = "Wait for the mount deployment to finish"

    def finished():
        status = bench.api("GET", f"deployments/{deployment}")["status"]
        check(status in ("queued", "in_progress", "finished"), "The deployment with the managed mount failed")
        return status == "finished"

    wait(finished, "a finished mount deployment", 150)
    bench.step = "Inspect the deployed container and its mounts"

    def container():
        ids = docker("ps", "--filter", f"label=coolify.applicationUuid={app}", "--filter",
                     f"label=coolify.pullRequestId={preview}", "--format", "{{.ID}}").splitlines()
        return inspect(ids[0]) if len(ids) == 1 and not (previous or "").startswith(ids[0]) else None

    return wait(container, "the running container for the mount deployment", 45)


def _deploy(bench, app, previous=None):
    return _release(bench, app, queue(bench, app), previous=previous)


def _in_container(row, script, *args):
    try:
        return docker("exec", row["Id"], "python", "-c", script, *args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The managed file operation failed in the container") from None


def _matches(row, target, content):
    script = ("import hashlib, pathlib, sys; p = pathlib.Path(sys.argv[1]); "
              "print(hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else '')")
    return _in_container(row, script, target) == hashlib.sha256(content.encode()).hexdigest()


def _mounts(row):
    return {entry["Destination"]: entry for entry in row["Mounts"]}


def test_PRFB_01(bench):
    """Keep a file made entirely of spaces distinct from an empty file."""
    app, target = _application(bench), "/bench/spaces.txt"
    content = " " * 37
    _mount(bench, app, target, content=content)
    row = _deploy(bench, app)
    bench.step = "Check the bytes of the whitespace-only mounted file"
    check(_matches(row, target, content), "The mounted file lost its spaces")


def test_PRFB_02(bench):
    """Write indented CRLF text with literal dollar signs and backslashes into a live mount."""
    app, target = _application(bench), "/bench/live.txt"
    storage = _mount(bench, app, target, content="before")
    row = _deploy(bench, app)
    bench.step = "Confirm the existing file before the content edit"
    check(_matches(row, target, "before"), "The initial content was not mounted")
    content = "  price=$25\r\nfolder=C:\\fixture\\notes"
    _update(bench, app, storage, content=content)
    bench.step = "Read the edited bytes in the same running container"
    wait(lambda: _matches(row, target, content), "the exact edited text in the live mounted file", 45)


def test_PRFB_03(bench):
    """Move a file mount to a name with spaces, accents, and a colon."""
    app = _application(bench)
    old_path, new_path = "/bench/old.txt", "/bench/été notes: version 2.txt"
    storage = _mount(bench, app, old_path, content="keep the bytes")
    first = _deploy(bench, app)
    _update(bench, app, storage, mount_path=new_path)
    second = _deploy(bench, app, first["Id"])
    bench.step = "Check the relocated mount and its original source"
    check(old_path not in _mounts(second) and new_path in _mounts(second),
          "The edited filename did not become the mounted destination")
    check(_matches(second, new_path, "keep the bytes"), "Moving the mount changed its content")


def test_PRFB_04(bench):
    """Preserve the full bytes recorded when a directory mount adopts an existing file."""
    app, directory, target = _application(bench), "/bench/tree", "/bench/adopted.txt"
    _mount(bench, app, directory, fs_path="./tree", is_directory=True)
    row = _deploy(bench, app)
    bench.step = "Write a long CRLF file from inside the directory mount"
    script = ("import pathlib, sys; pathlib.Path(sys.argv[1]).write_bytes("
              "b'  ' + b'x' * 140000 + bytes((13, 10)) + b'$fixture' + bytes((92,)) + b'path  ')")
    content = "  " + "x" * 140000 + "\r\n$fixture\\path  "
    _in_container(row, script, directory + "/adopt.txt")
    storage = _mount(bench, app, target, fs_path="./tree/adopt.txt", is_directory=True)
    bench.step = "Wait for the directory request to adopt the existing file"

    def adopted():
        for entry in bench.api("GET", _storages(app))["file_storages"]:
            if entry["uuid"] == storage and not entry["is_directory"]:
                return entry
        return None

    record = wait(adopted, "the adopted storage to be a file", 45)
    bench.step = "Compare the adopted record with the file in the container"
    check(_matches(row, directory + "/adopt.txt", content), "Adopting the file changed its original bytes")
    check(record.get("content") == content, "The adopted long file lost bytes in storage")


def test_PRFB_05(bench):
    """Keep the file mode when editing content in a live mount."""
    app, target = _application(bench), "/bench/mode.txt"
    storage = _mount(bench, app, target, content="initial")
    row = _deploy(bench, app)
    bench.step = "Edit the file and set its mode from inside the container"
    _in_container(row, "import pathlib, sys; p = pathlib.Path(sys.argv[1]); "
                  "p.write_text('application edit'); p.chmod(0o644)", target)
    _update(bench, app, storage, content="edited")
    bench.step = "Check the new content and the mode of that same file"
    wait(lambda: _matches(row, target, "edited"), "the edited mounted content", 45)
    script = "import os, stat, sys; print(oct(stat.S_IMODE(os.stat(sys.argv[1]).st_mode)))"
    check(_in_container(row, script, target) == "0o644", "The content edit changed the mounted file mode")


def test_PRFB_06(bench):
    """Give a cloned application its own copy of a managed file mount."""
    app, target = _application(bench), "/bench/clone.txt"
    _mount(bench, app, target, content="original")
    original = _deploy(bench, app)
    bench.step = "Clone the application to the same Docker destination"
    destination = bench.api("GET", f"servers/{bench.server}/destinations")[0]["uuid"]
    clone = bench.api("POST", f"applications/{app}/clone", 201,
                      dict(destination_uuid=destination, name=name(), clone_volumes=False))["uuid"]
    copy = _deploy(bench, clone)
    bench.step = "Compare the bind sources and write through the cloned mount"
    check(target in _mounts(original) and target in _mounts(copy), "The clone did not receive the file mount")
    _in_container(copy, "import pathlib, sys; pathlib.Path(sys.argv[1]).write_text('clone only')", target)
    check(_matches(original, target, "original"), "A write through the clone changed the original file")
    check(_mounts(original)[target]["Source"] != _mounts(copy)[target]["Source"],
          "The clone reused the original managed file source")


def test_PRFB_07(bench):
    """Remove a deleted managed file mount and its preview copy."""
    app, target, pr = _application(bench), "/bench/preview.txt", 47
    storage = _mount(bench, app, target, content="preview fixture")
    _update(bench, app, storage, is_preview_suffix_enabled=True)
    bench.step = "Deploy a preview using its own copy of the mounted file"
    bench.api("PATCH", f"applications/{app}/envs", 201,
              dict(key="TEST_MARKER", value=name(), is_preview=True, is_runtime=True, is_buildtime=False))
    preview = bench.api("POST", f"applications/{app}/previews", 201,
                        dict(pull_request_id=pr, docker_tag="1", instant_deploy=True))
    row = _release(bench, app, preview["deployment_uuid"], preview=pr)
    bench.step = "Identify the running preview mount and its managed source"
    mount = _mounts(row).get(target)
    check(mount and _matches(row, target, "preview fixture"), "The preview has no managed file")
    source = PurePosixPath(mount["Source"])
    check(source.is_relative_to(PurePosixPath("/data/coolify/applications") / app)
          and source.name.endswith(f"-pr-{pr}"), "The preview did not receive a separate managed source")
    bench.step = "Delete the file storage and check its preview data"
    bench.api("DELETE", f"{_storages(app)}/{storage}")
    result = subprocess.run(["sudo", "-n", "sh", "-c", 'test ! -e "$1" || exit 3', "sh", str(source)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
    check(result.returncode in (0, 3), "Could not check the removed preview file on the host")
    check(result.returncode == 0, "Deleting the mount left its managed preview file on the host")


def test_PRFB_08(bench):
    """Keep a managed source when deleting only one of its two mounts."""
    app, first, second = _application(bench), "/bench/one.txt", "/bench/two.txt"
    storage = _mount(bench, app, first, content="shared file", fs_path="./shared.txt")
    _mount(bench, app, second, fs_path="./shared.txt")
    before = _deploy(bench, app)
    bench.step = "Confirm both destinations read the shared source"
    wait(lambda: _matches(before, first, "shared file") and _matches(before, second, "shared file"),
         "both mounts to read the same managed file", 45)
    bench.step = "Delete only the first mount"
    bench.api("DELETE", f"{_storages(app)}/{storage}")
    after = _deploy(bench, app, before["Id"])
    bench.step = "Check the removed destination and the remaining file"
    check(first not in _mounts(after), "The deleted mount was still attached after deployment")
    check(_matches(after, second, "shared file"), "Deleting one mount removed the shared file")
