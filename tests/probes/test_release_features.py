"""New features of the 4.8 release: static sites from archives, the command API and InfluxDB."""
import io
import os
import re
import subprocess
import tarfile
import time
import uuid

import httpx
import pytest

from ci.security import postgres_query

from ..bench import check, docker, name, token, wait
from ..deployment import containers, queue, wait_for_deployment
from ..running import application, database, host, inspect, running
from ..workloads import healthy

INFLUXDB = "influxdb:2.9-alpine"


def _upload(bench, files, application=None):
    """Upload a tar.gz that is built in memory. A name that ends with a slash is a folder."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", format=tarfile.GNU_FORMAT) as archive:
        for path, text in files.items():
            entry = tarfile.TarInfo(path.rstrip("/"))
            if path.endswith("/"):
                entry.type, entry.mode = tarfile.DIRTYPE, 0o755
                archive.addfile(entry)
            else:
                data = text.encode()
                entry.size = len(data)
                archive.addfile(entry, io.BytesIO(data))
    bench.step = "Upload the site archive"
    fields = {"upload_id": str(uuid.uuid4())}
    if application:
        fields["application_uuid"] = application
    reply = bench.http.post("applications/archive/uploads", data=fields,
                            files={"file": ("site.tar.gz", buffer.getvalue(), "application/gzip")})
    check(reply.status_code == 201, f"The archive upload expected HTTP 201, got {reply.status_code}")
    return reply.json()


def _site(bench, files, must_store=False):
    """Create a static site from an archive and wait for its first deployment.

    When Go cannot store the upload, only PRNF-11 fails. The other cases are skipped, so they count as blocked.
    """
    server = host(bench)
    project = bench.project()
    upload = _upload(bench, files)
    bench.step = "Create a site from the archive"
    reply = bench.http.post("applications/archive", json=dict(
        project_uuid=project, environment_name="production", server_uuid=server, name=name(),
        autogenerate_domain=False, upload_id=upload["upload_id"]))
    unstored = reply.status_code == 422 and reply.json().get("message", "").startswith("The upload cannot be stored.")
    if unstored and not bench.php and not must_store:
        pytest.skip("Coolify could not store the uploaded archive; see PRNF-11")
    check(not unstored, "Coolify accepted the upload but could not store it for the new site")
    check(reply.status_code == 201, f"Creating the site expected HTTP 201, got {reply.status_code}")
    row = reply.json()
    check(row.get("deployment_uuid"), "The new site has no deployment")
    wait_for_deployment(bench, row["deployment_uuid"])
    return row["uuid"], upload["sha"]


def _publish(bench, app, files):
    """Make another archive the current version. Return the deployment UUID without waiting."""
    upload = _upload(bench, files, app)
    bench.step = "Deploy the new archive"
    return bench.api("POST", f"applications/{app}/archive", 201,
                     {"upload_id": upload["upload_id"]})["deployment_uuid"]


def _get(app, path):
    """Read a path from the only container of the site, or None while it cannot answer."""
    try:
        ids = containers(app)
        if len(ids) != 1:
            return None
        address = docker("inspect", "-f", "{{.NetworkSettings.Networks.coolify.IPAddress}}", ids[0])
        return httpx.get(f"http://{address}{path}", timeout=3, trust_env=False)
    except (subprocess.CalledProcessError, httpx.HTTPError, httpx.InvalidURL):
        return None


def _serves(bench, app, path, text, message):
    bench.step = "Read a page from the site"

    def probe():
        reply = _get(app, path)
        return reply is not None and reply.status_code == 200 and reply.text == text

    end = time.monotonic() + 45
    while not probe():
        check(time.monotonic() < end, message)
        time.sleep(1)


def test_PRNF_01(bench):
    """Serve a site at the root when its archive has macOS metadata next to the folder."""
    app, _ = _site(bench, {"._site": "metadata", "site/": "", "site/._index.html": "metadata",
                         "site/index.html": "home"})
    _serves(bench, app, "/", "home", "The home page of the archived folder is not at the root of the site")


def test_PRNF_02(bench):
    """Apply the single-page application setting of an archive site on the next upload."""
    app, _ = _site(bench, {"index.html": "one"})
    _serves(bench, app, "/", "one", "The first version is not served")
    bench.step = "Turn on the single-page application setting"
    bench.api("PATCH", "applications/" + app, 200, {"is_spa": True})
    wait_for_deployment(bench, _publish(bench, app, {"index.html": "two"}))
    _serves(bench, app, "/", "two", "The second version is not served")
    _serves(bench, app, "/deep/link", "two", "An unknown path does not serve index.html with the setting on")


def test_PRNF_03(bench):
    """Restart an archive site after the deployment of a new upload failed."""
    app, _ = _site(bench, {"index.html": "one"})
    _serves(bench, app, "/", "one", "The first version is not served")
    # An allow list in .dockerignore makes this build fail at present.
    deployment = _publish(bench, app, {".dockerignore": "*\n!index.html\n", "index.html": "two"})
    bench.step = "Wait for the second deployment to end"

    def ended():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        return None if status in ("queued", "in_progress") else status

    status = wait(ended, "the end of the second deployment", 150)
    current = "two" if status == "finished" else "one"
    _serves(bench, app, "/", current, "The running site changed after the failed deployment")
    wait_for_deployment(bench, queue(bench, app, restart=True))
    _serves(bench, app, "/", current, "The restart did not keep the running version")


def test_PRNF_04(bench):
    """Deploy an archive with a .dockerignore file that lists only the site files to keep."""
    app, _ = _site(bench, {".dockerignore": "*\n!index.html\n", "index.html": "home", "notes.txt": "private"})
    _serves(bench, app, "/", "home", "The site is not served")


def _terminal(bench, route, command, **fields):
    """Run a command with a token that has the terminal ability."""
    php = os.environ["CLUSTER"] == "php"
    bench.step = "Create a token with the terminal ability"
    if php:
        script = (r'$user = App\Models\User::findOrFail(0); '
                  r'echo $user->createToken("testbench", ["read","write","terminal"], null, 0)'
                  r'->plainTextToken, PHP_EOL;')
        found = re.search(r"^\d+\|\S+$", docker("exec", "coolify", "php", "artisan", "tinker",
                                               "--execute", script), re.M)
        check(found, "No token with the terminal ability was issued")
        bearer = found[0]
    else:
        try:
            bearer = docker("exec", "coolify", "coolify", "api:token", name(),
                            "--abilities=terminal", "--days=1").splitlines()[-1]
        except subprocess.CalledProcessError:
            bearer = token("root")
    headers = {"Authorization": "Bearer " + bearer}
    bench.step = "Turn on terminal access for the server"
    bench.api("PATCH", "servers/" + bench.server, 201, {"is_terminal_enabled": True})
    data = dict(command=command, **fields)
    bench.step = "Run a command in the application container"
    reply = bench.http.post(route + "/exec", json=data, headers=headers)
    if reply.status_code == 403:
        # The API is off by default for the instance and the team, and has no API switch.
        bench.step = "Turn on the terminal API"
        if php:
            docker("exec", "coolify", "php", "artisan", "tinker", "--execute",
                   r'App\Models\InstanceSettings::findOrFail(0)->forceFill(["is_terminal_api_enabled" => true])->save(); '
                   r'App\Models\Team::findOrFail(0)->forceFill(["is_terminal_api_enabled" => true])->save();')
        elif os.environ["DATABASE"] != "sqlite":
            postgres_query("UPDATE instance_settings SET is_terminal_api_enabled = true", "coolify")
            postgres_query("UPDATE teams SET is_terminal_api_enabled = true WHERE id = 0", "coolify")
        else:
            pytest.skip("The terminal API cannot be turned on in this install")
        bench.step = "Run a command in the application container"
        reply = bench.http.post(route + "/exec", json=data, headers=headers)
    check(reply.status_code == 200, f"The command expected HTTP 200, got {reply.status_code}")
    return reply.json()


def test_PRNF_05(bench):
    """Return the real exit code of a command that exits with 143."""
    route, _, _ = application(bench)
    result = _terminal(bench, route, "echo done; exit 143")
    check(result["exit_code"] == 143, "The command API changed exit code 143 although nothing timed out")


def test_PRNF_06(bench):
    """Stop the whole command in the container when it reaches its timeout."""
    route, _, container = application(bench)
    result = _terminal(bench, route, "sh -c 'sleep 6; touch /tmp/late' >/dev/null 2>&1; true", timeout=2)
    check(result["exit_code"] == 124, "The command did not report a timeout")
    bench.step = "Check that the timed out command did not continue"
    time.sleep(8)
    state = docker("exec", container["Id"], "sh", "-c", "test -e /tmp/late && echo present || echo absent")
    check(state == "absent", "The command continued in the container after the reported timeout")


def _influx(bench, **fields):
    """Create and start InfluxDB and wait until Coolify shows it as running."""
    route, _ = database(bench, "influxdb", INFLUXDB, **fields)
    key = route.split("/")[1]
    bench.step = "Wait for healthy InfluxDB"
    started = healthy(key)
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "running status of InfluxDB", 150)
    return route, key, started


def _signs_in(key, user, password):
    row = inspect(key)
    if not row or not row["State"]["Running"]:
        return False
    address = next((n["IPAddress"] for n in row["NetworkSettings"]["Networks"].values() if n["IPAddress"]), None)
    try:
        reply = httpx.post(f"http://{address}:8086/api/v2/signin", auth=(user, password), timeout=3, trust_env=False)
    except (httpx.HTTPError, httpx.InvalidURL):
        return False
    return reply.status_code == 204


def test_PRNF_07(bench):
    """Refuse a new InfluxDB admin token after the first start."""
    route, _, _ = _influx(bench)
    bench.step = "Wait for the recorded first start"
    # Go records the first start after the running status. PHP never records it.
    end = time.monotonic() + 30
    while not bench.api("GET", route).get("started_at") and time.monotonic() < end:
        time.sleep(2)
    bench.step = "Change the admin token of the started database"
    reply = bench.http.patch(route, json={"influxdb_admin_token": "Replacement1234567890"})
    check(reply.status_code == 422,
          f"A token change after the first start expected HTTP 422, got {reply.status_code}")


def test_PRNF_08(bench):
    """Refuse an InfluxDB admin password that is too short or start the database with it."""
    server = host(bench)
    project = bench.project()
    data = dict(project_uuid=project, environment_name="production", server_uuid=server, image=INFLUXDB,
                name=name(), influxdb_admin_password="Short12")
    bench.step = "Create InfluxDB with a password of seven characters"
    reply = bench.http.post("databases/influxdb", json=data)
    check(reply.status_code in (201, 422), f"Expected HTTP 201 or 422, got {reply.status_code}")
    if reply.status_code == 422:
        return
    route = "databases/" + reply.json()["uuid"]
    bench.api("POST", route + "/start", 200, {})
    key = route.split("/")[1]
    running(bench, key)
    bench.step = "Sign in with the accepted password"
    try:
        wait(lambda: _signs_in(key, "influx", "Short12"), "a sign in with the accepted password", 90)
    finally:
        # A container that keeps failing must not slow down the next cases.
        bench.http.post(route + "/stop", json={})


def test_PRNF_09(bench):
    """Roll an archive site back to its first version and keep it after a restart."""
    app, first = _site(bench, {"site/": "", "site/index.html": "one", "site/old.txt": "old"})
    _serves(bench, app, "/old.txt", "old", "The first version is not served")
    wait_for_deployment(bench, _publish(bench, app, {"site/": "", "site/index.html": "two"}))
    _serves(bench, app, "/", "two", "The second version is not served")
    check(_get(app, "/old.txt").status_code == 404, "A file that the second archive removed is still served")
    bench.step = "Roll back to the first version"
    row = bench.api("POST", f"applications/{app}/rollback", 200, {"commit": first})
    wait_for_deployment(bench, row["deployment_uuid"])
    _serves(bench, app, "/", "one", "The rollback does not serve the first version")
    wait_for_deployment(bench, queue(bench, app, restart=True))
    _serves(bench, app, "/", "one", "The restart left the rolled back version")


def test_PRNF_10(bench):
    """Sign in with the saved InfluxDB values and keep the data through a restart."""
    values = dict(influxdb_admin_user="probe_admin", influxdb_admin_password="ProbePassword123",
                  influxdb_org="probe_org", influxdb_bucket="probe_bucket")
    route, key, started = _influx(bench, **values)
    saved = bench.api("GET", route)
    check(all(saved.get(field) == value for field, value in values.items() if field != "influxdb_admin_password"),
          "The saved InfluxDB values differ from the request")
    check(_signs_in(key, "probe_admin", "ProbePassword123"), "The saved user and password cannot sign in")
    secret = saved.get("influxdb_admin_token")
    check(secret, "The token with read:sensitive does not show the admin token")

    def influx(*args):
        try:
            return docker("exec", key, "influx", *args, "--org", "probe_org", "--token", secret)
        except subprocess.CalledProcessError:
            return None

    bench.step = "Write a point with the saved token"
    check(influx("write", "--bucket", "probe_bucket", "probe value=7i") is not None, "The write failed")
    time.sleep(10)  # A restart just after a start is dropped.
    bench.step = "Restart InfluxDB"
    bench.api("POST", route + "/restart", 200, {})
    healthy(key, started)
    bench.step = "Read the point after the restart"
    rows = influx("query", 'from(bucket: "probe_bucket") |> range(start: -1h)')
    check(rows is not None and "probe" in rows.replace("probe_bucket", ""), "The point is gone after the restart")


def test_PRNF_11(bench):
    """Create and deploy a static site from an uploaded archive."""
    site = _site(bench, {"index.html": "home"}, must_store=True)
    _serves(bench, site[0], "/", "home", "The new site is not served")
