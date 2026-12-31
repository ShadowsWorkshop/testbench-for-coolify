import re
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout

from ..bench import CheckFailed, check, name, open_screen, wait
from ..deployment import DOCKERFILE, create, deploy, queue, wait_for_deployment
from ..running import host


def _new_key(bench):
    bench.step = "Save a throwaway SSH key"
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)], check=True)
        return bench.api("POST", "security/keys", 201,
                         {"name": name(), "private_key": path.read_text()})["uuid"]


def _server_key(bench, server):
    """Return the saved key row of a server. Its content is never used in a message."""
    number = bench.api("GET", "servers/" + server)["private_key_id"]
    rows = [row for row in bench.api("GET", "security/keys") if row["id"] == number]
    check(len(rows) == 1, "The key of the server is missing from the key list")
    return rows[0]


def _rotation_state(page, attempt):
    """Report only fixed labels and flags, including a dialog hidden from accessibility."""
    labels = ("Rotate key", "Rotate again", "Rotating...", "Delete old key", "Close")
    ordinal = "second" if attempt == 2 else "first"
    try:
        dialogs = page.get_by_role("dialog", name="Rotate key", exact=True, include_hidden=True)
        visible = [dialog for dialog in dialogs.all() if dialog.is_visible()]
        if not visible:
            return f"{ordinal} rotation, no visible rotation dialog"
        states = []
        for dialog in visible:
            hidden = dialog.evaluate("node => node.closest('[aria-hidden=true]') !== null", timeout=1000)
            buttons = []
            for label in labels:
                candidates = dialog.get_by_role("button", name=label, exact=True, include_hidden=True)
                for button in candidates.all():
                    if button.is_visible():
                        disabled = "yes" if button.is_disabled(timeout=1000) else "no"
                        buttons.append(f"{label} (disabled {disabled})")
            listing = ", ".join(buttons) or "none"
            states.append(f"aria-hidden {'yes' if hidden else 'no'}, visible buttons {listing}")
        return f"{ordinal} rotation, " + " / ".join(states)
    except BrowserError:
        return f"{ordinal} rotation, dialog state unavailable"


def _rotate(bench, page, key, *, attempt=1):
    """Open the key in the dashboard and start its rotation. Return the rotation dialog."""
    bench.step = "Give the key a unique name"
    title = name()
    bench.api("PATCH", "security/keys/" + key, 201, {"name": title})
    bench.step = "Start the key rotation in the dashboard"
    open_screen(page, "/security/private-key")
    missing = "the edit button of the key"
    try:
        page.get_by_role("button", name="Edit " + title, exact=True).click(timeout=60_000)
        missing = "the Rotate key button in the key editor"
        editor = page.get_by_role("dialog", name="Edit Private Key")
        editor.get_by_role("button", name="Rotate key", exact=True).click(timeout=60_000)
    except BrowserTimeout:
        raise CheckFailed("The dashboard does not offer " + missing) from None
    dialog = page.get_by_role("dialog", name="Rotate key", exact=True)
    try:
        dialog.get_by_role("button", name=re.compile("^Rotate (key|again)$")).click(timeout=60_000)
    except BrowserTimeout:
        detail = _rotation_state(page, attempt)
        raise CheckFailed(f"The dashboard does not offer the confirm button of the rotation ({detail})") from None
    return dialog


def _move(bench, page, server, *, attempt=1):
    old = _server_key(bench, server)
    _rotate(bench, page, old["uuid"], attempt=attempt)
    bench.step = "Wait for the server to use the new key"
    wait(lambda: bench.api("GET", "servers/" + server)["private_key_id"] != old["id"],
         "the server on a new key", 180)
    return old, _server_key(bench, server)


def _deploys(bench):
    _, app, _, _ = create(bench)
    deploy(bench, app)


def _ended(bench, deployment):
    def probe():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        return None if status in ("queued", "in_progress") else status

    return wait(probe, "the end of the deployment", 180)


def _slow(bench, seconds):
    _, app, _, _ = create(bench, dockerfile=f"{DOCKERFILE}\nRUN sleep {seconds} && echo {name()}\n")
    return app


@contextmanager
def _setting(bench, server, field, value, default):
    bench.step = "Save the server setting"
    bench.api("PATCH", "servers/" + server, 201, {field: value})
    try:
        yield
    finally:
        bench.http.patch("servers/" + server, json={field: default})


def _remote_server(bench):
    """Save a server on a documentation address that nothing answers."""
    key = _new_key(bench)
    bench.step = "Save an unreachable server"
    address = f"198.51.100.{int(name()[-2:], 16) % 250 + 1}"
    server = bench.api("POST", "servers", 201, {
        "name": name(), "ip": address, "private_key_uuid": key, "instant_validate": False})["uuid"]
    return server, key


def test_PRKR_01(bench):
    """Use the newly selected server key for the next deployment."""
    server = host(bench)
    _, app, _, _ = create(bench)
    deploy(bench, app)
    original = _server_key(bench, server)["uuid"]
    other = _new_key(bench)
    bench.step = "Select a key that the server does not accept"
    reply = bench.http.patch("servers/" + server, json={"private_key_uuid": other})
    check(reply.status_code in (201, 422), f"The key change returned HTTP {reply.status_code}")
    if reply.status_code == 422:
        return  # Coolify may refuse a key that the server does not accept.
    try:
        bench.step = "Deploy with the key that the server does not accept"
        response = bench.http.post("deploy", json={"uuid": app})
        if response.status_code == 200:
            rows = response.json().get("deployments") or []
            if rows and rows[0].get("deployment_uuid"):
                check(_ended(bench, rows[0]["deployment_uuid"]) != "finished",
                      "The deployment still used the previous key")
    finally:
        bench.http.patch("servers/" + server, json={"private_key_uuid": original})
        bench.http.post(f"servers/{server}/validate", json={})


def test_PRKR_02(bench, page):
    """Deploy after the server key was rotated."""
    server = host(bench)
    _deploys(bench)
    old, new = _move(bench, page, server)
    check(old["fingerprint"] != new["fingerprint"], "The rotation kept the same key")
    _deploys(bench)


def test_PRKR_03(bench, page):
    """Rotate the new server key a second time and deploy."""
    server = host(bench)
    first, second = _move(bench, page, server)
    _, third = _move(bench, page, server, attempt=2)
    check(len({first["fingerprint"], second["fingerprint"], third["fingerprint"]}) == 3,
          "A rotation reused an earlier key")
    _deploys(bench)


def test_PRKR_04(bench, page):
    """Keep the old key of a Git application when the server key is rotated."""
    server = host(bench)
    project = bench.project()
    key = _server_key(bench, server)
    bench.step = "Create a stopped Git application with the server key"
    bench.api("POST", "applications/private-deploy-key", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server, name=name(),
        private_key_uuid=key["uuid"], git_repository="git@probe.invalid:bench/repository.git",
        git_branch="main", build_pack="nixpacks", ports_exposes="8080", autogenerate_domain=False,
        instant_deploy=False))
    old, _ = _move(bench, page, server)
    bench.step = "Check that the old key is still there for the application"
    check(bench.api("GET", "security/keys/" + old["uuid"])["fingerprint"] == old["fingerprint"],
          "The old key changed")
    bench.api("DELETE", "security/keys/" + old["uuid"], 422)
    _deploys(bench)


def test_PRKR_05(bench, page):
    """Keep the old key of a server that cannot be reached during a rotation."""
    host(bench)
    server, key = _remote_server(bench)
    before = bench.api("GET", "servers/" + server)["private_key_id"]
    dialog = _rotate(bench, page, key)
    bench.step = "Wait for the end of the rotation"
    try:
        dialog.get_by_role("button", name="Rotate again", exact=True).wait_for(timeout=180_000)
    except BrowserTimeout:
        raise CheckFailed(f"The rotation did not end ({_rotation_state(page, 1)})") from None
    check(bench.api("GET", "servers/" + server)["private_key_id"] == before,
          "The unreachable server moved to a new key")


def test_PRKR_06(bench):
    """Keep the key and deploy after its name and description are edited."""
    server = host(bench)
    before = _server_key(bench, server)
    title = name()
    bench.step = "Edit the name and description of the server key"
    bench.api("PATCH", "security/keys/" + before["uuid"], 201, {"name": title, "description": "0"})
    after = _server_key(bench, server)
    check(after["name"] == title and after["description"] == "0", "The edit was not saved")
    check(after["fingerprint"] == before["fingerprint"], "The edit changed the key")
    _deploys(bench)


def test_PRKR_07(bench):
    """Run one build at a time when the server allows one concurrent build."""
    server = host(bench)
    apps = [_slow(bench, 30), _slow(bench, 30)]
    with _setting(bench, server, "concurrent_builds", 1, 2):
        first, second = [queue(bench, app) for app in apps]
        bench.step = "Watch both deployments"

        def probe():
            states = [bench.api("GET", "deployments/" + uuid)["status"] for uuid in (first, second)]
            check(states != ["in_progress", "in_progress"], "Two builds ran at the same time")
            return all(state not in ("queued", "in_progress") for state in states)

        wait(probe, "the end of both deployments", 180)
        wait_for_deployment(bench, first)
        wait_for_deployment(bench, second)


def test_PRKR_08(bench):
    """Stop a build that runs longer than the deployment timeout of the server."""
    server = host(bench)
    app = _slow(bench, 120)
    with _setting(bench, server, "dynamic_timeout", 30, 3600):
        deployment = queue(bench, app)
        bench.step = "Wait for the deployment timeout"
        check(_ended(bench, deployment) != "finished", "The build ran past the deployment timeout")


def test_PRKR_09(bench):
    """Delete a server after its resource and then delete its unused key."""
    host(bench)
    server, key = _remote_server(bench)
    project = bench.project()
    bench.step = "Create a stopped application on this server"
    app = bench.api("POST", "applications/dockerimage", 201, dict(
        project_uuid=project, environment_name="production", server_uuid=server, name=name(),
        docker_registry_image_name="localhost:5000/testbench", docker_registry_image_tag="1",
        ports_exposes="8080", autogenerate_domain=False, instant_deploy=False))["uuid"]
    bench.step = "Refuse to delete a server with a resource"
    bench.api("DELETE", "servers/" + server, 400)
    bench.api("DELETE", "security/keys/" + key, 422)
    bench.step = "Delete the resource and then the server"
    bench.api("DELETE", "applications/" + app)
    wait(lambda: bench.http.get("applications/" + app).status_code == 404, "the application removal", 90)
    bench.api("DELETE", "servers/" + server)
    bench.step = "Delete the unused key"

    def removed():
        status = bench.http.delete("security/keys/" + key).status_code
        check(status < 500, f"Deleting the unused key got HTTP {status}")
        return status == 200

    wait(removed, "the removal of the unused key", 120)
