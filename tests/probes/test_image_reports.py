"""Image-report case report for v4.8.0-rc.2.

| PRIS | Behavior | Source to inspect | Promise | Expected |
| --- | --- | --- | --- | --- |
| 01 | Limits, zero rescan interval and server off | ServerImageScanningController.php:203, ImageRescanJob.php:149 | Settings API and report off reason | Unsure |
| 02 | Team, server and app precedence | ImageScanPolicyResolver.php:35, 225, RefreshImageScanSummariesJob.php:29 | Inherited rules and per-app opt-out | Unsure |
| 03 | Count, filters, aliases and pages | VulnerabilitiesController.php:249–263, SecurityStatus.php:282 | Filtered total before pagination; summary counts unique meaningful findings | Unsure |
| 04 | Active and expired ignores | IgnoreMatcher.php:30, VulnerabilitiesController.php:295 | A dated ignore stops applying after expiry | Unsure |
| 05 | Move, clone and delete | TeamVulnerabilities.php:101, HasImageScans.php:19 | Ownership follows a move; a clone starts without scan history | Unsure |
| 06 | Current digest-pinned local image | ResourceScans.php:454, ScanImage.php:820 | Deployment order takes precedence over scan time | Unsure |
| 07 | Two Compose parts, one image | ResourceScans.php:207, 272 | A scan of a shared image can cover both parts | Pass |

The report cases seed synthetic scanner output in the disposable runner DB.
PRIS-06 deploys real images and checks report selection, not scanner attachment.
PRIS-07 seeds Compose configuration without deploying it. Policy and ignore
writes are fixture setup because these controls lack REST write routes.
Notification settings and delivery, scanner downloads, and automatic rescans
remain untested. Scanner setup and database download time were not measured.
Compared the Go API handlers and report loader. No security findings.
The runtime tests have not run.
"""

import json
import os
import secrets
import subprocess
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx

from ..bench import CheckFailed, check, name, wait
from ..deployment import containers, create, queue
from ..running import IMAGE, host, inspect


APP = r"App\Models\Application"
TEAM = r"App\Models\Team"
SERVER = r"App\Models\Server"
REPO = IMAGE.rsplit(":", 1)[0]


def run(*args, data=None, timeout=30, failure="The fixture command failed"):
    try:
        return subprocess.check_output(args, input=data, stderr=subprocess.DEVNULL,
                                       text=True, timeout=timeout).strip()
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed(failure) from None


def sql(statement):
    """Seed or read test records on the disposable runner only."""
    if os.environ["DATABASE"] == "sqlite":
        script = ("import sqlite3, sys; "
                  "db=sqlite3.connect('/data/coolify/sqlite/coolify.sqlite', timeout=10); "
                  "rows=db.execute(sys.stdin.read()).fetchall(); db.commit(); "
                  "print('\\n'.join(str(row[0]) for row in rows))")
        return run("sudo", "/usr/bin/python3", "-c", script, data=statement,
                   failure="Could not apply the SQLite report fixture")
    return run("docker", "exec", "-i", "coolify-db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
               "-U", "coolify", "-d", "coolify", data=statement,
               failure="Could not apply the PostgreSQL report fixture")


def quoted(value):
    return "'" + value.replace("'", "''") + "'"


def row_id(table, uuid, field="uuid"):
    value = sql(f"SELECT id FROM {table} WHERE {field}={quoted(uuid)}")
    check(value.isdecimal(), "The report fixture record was not found")
    return int(value)


def timestamp(days=0):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def settings_route(bench):
    return f"servers/{host(bench)}/image-scanning"


def application(bench, **settings):
    host(bench)
    _, app, _, _ = create(bench)
    bench.step = "Set the application report options"
    bench.api("PATCH", f"applications/{app}", 200, {"is_image_scan_enabled": True} | settings)
    return app


@contextmanager
def reports_enabled(bench, *, enabled=True):
    """Allow report reads without queuing scanner preparation or rescans."""
    bench.step = "Set the fixture server report state"
    server = row_id("servers", host(bench))
    selector = f"WHERE server_id={server}"
    old = sql(f"SELECT CASE WHEN is_image_scan_enabled THEN 1 ELSE 0 END FROM server_settings {selector}")
    check(old in ("0", "1"), "The current fixture server scan state is missing")
    sql(f"UPDATE server_settings SET is_image_scan_enabled={'TRUE' if enabled else 'FALSE'} {selector}")
    try:
        yield server
    finally:
        sql(f"UPDATE server_settings SET is_image_scan_enabled={'TRUE' if old == '1' else 'FALSE'} {selector}")


def finding(identifier, severity="high", *, kev=False, fixed=False):
    return dict(id=identifier, aliases=[f"fixture-alias-{identifier}"], severity=severity,
                package="fixture-package", version="1.0", type="apk", kev=kev,
                fixState="fixed" if fixed else "not-fixed", fixedIn="1.1" if fixed else None)


def scan(bench, server, app, findings, *, image=IMAGE, image_id=None,
         repo_digest=None, deployment=None, age=0, builds=False):
    bench.step = "Seed a completed synthetic image report"
    owner = row_id("applications", app)
    uuid = name()
    image_id = image_id or "sha256:" + secrets.token_hex(32)
    deployment_id = (row_id("application_deployment_queues", deployment, "deployment_uuid")
                     if deployment else "NULL")
    date = quoted(timestamp(age))
    sql(f"""INSERT INTO image_scans
        (uuid, server_id, image_id, repo_digest, resource_type, resource_id, image_ref,
         deployment_queue_id, status, findings, summary, builds_image, scanned_at,
         grype_db_built_at, created_at, updated_at)
        VALUES ({quoted(uuid)}, {server}, {quoted(image_id)},
         {quoted(repo_digest) if repo_digest else 'NULL'}, {quoted(APP)}, {owner}, {quoted(image)},
         {deployment_id}, 'completed', {quoted(json.dumps(findings))}, '{{}}',
         {'TRUE' if builds else 'FALSE'}, {date}, {date}, {date}, {date})""")
    return uuid


def report(bench, app, **filters):
    bench.step = "Read the application image report"
    route = f"applications/{app}/vulnerabilities"
    reply = bench.http.get(route, params=filters)
    check(reply.status_code == 200, f"Expected HTTP 200 from the image report, got {reply.status_code}")
    return reply.json(), reply.headers.get("X-Total-Count")


def ids(rows):
    return [row["scan_uuid"] for row in rows["images"]]


def test_PRIS_01(bench):
    """Persist scanner limits and stop exposing reports when the server is disabled."""
    route = settings_route(bench)
    app = application(bench)
    bench.step = "Read the previous scanner limits"
    previous = bench.api("GET", route)
    limits = dict(image_scan_syft_timeout=300, image_scan_grype_timeout=1200, image_rescan_days=0)
    with reports_enabled(bench) as server:
        scan(bench, server, app, [])
        check(report(bench, app)[0]["images"], "The enabled server did not expose the stored report")
        try:
            bench.step = "Disable scanning and save independent scanner limits"
            bench.api("PATCH", route, 200, limits | {"is_image_scan_enabled": False})
            saved = bench.api("GET", route)
            check(all(saved.get(key) == value for key, value in limits.items()),
                  "The scanner limits or zero-day rescan setting did not persist")
            row, _ = report(bench, app)
            check(row["off_reason"] == "server" and not row["images"],
                  "Disabling the server did not hide its stored image report")
        finally:
            bench.step = "Restore the fixture scanner limits"
            bench.api("PATCH", route, 200, {key: previous[key] for key in limits})


def policy(scope, owner, enabled):
    sql(f"""INSERT INTO image_scan_policies (uuid, scope_type, scope_id, count_medium)
            VALUES ({quoted(name())}, {quoted(scope)}, {owner}, {'TRUE' if enabled else 'FALSE'})
            ON CONFLICT (scope_type, scope_id) DO UPDATE SET count_medium=excluded.count_medium""")


def test_PRIS_02(bench):
    """Resolve medium-finding policy from the application before the server and team."""
    app = application(bench)
    resource = row_id("applications", app)
    with reports_enabled(bench) as server:
        scan(bench, server, app, [finding("fixture-medium", "medium", fixed=True)], builds=True)
        scopes = ((TEAM, 0), (SERVER, server), (APP, resource))
        previous = {}
        for scope, owner in scopes:
            where = f"scope_type={quoted(scope)} AND scope_id={owner}"
            previous[where] = sql("SELECT CASE WHEN count_medium IS NULL THEN 'NULL' "
                                  f"WHEN count_medium THEN 'TRUE' ELSE 'FALSE' END FROM image_scan_policies WHERE {where}")
        bench.step = "Seed a team policy that includes medium findings"
        try:
            policy(TEAM, 0, True)
            check(report(bench, app)[0]["security"]["medium_count"] == 1, "The application did not inherit the team policy")
            bench.step = "Seed a server policy that excludes medium findings"
            policy(SERVER, server, False)
            check(report(bench, app)[0]["security"]["medium_count"] == 0, "The server policy did not override the team")
            bench.step = "Seed an application policy that includes medium findings"
            policy(APP, resource, True)
            check(report(bench, app)[0]["security"]["medium_count"] == 1,
                  "The application policy did not override the server")
            bench.step = "Turn off scanning for just this application"
            bench.api("PATCH", f"applications/{app}", 200, {"is_image_scan_enabled": False})
            row, _ = report(bench, app)
            check(row["off_reason"] == "application" and not row["findings"],
                  "The application setting did not override the enabled server")
        finally:
            bench.step = "Restore the fixture report policies"
            for where, value in previous.items():
                if value:
                    check(value in ("NULL", "TRUE", "FALSE"), "The previous policy value is invalid")
                    sql(f"UPDATE image_scan_policies SET count_medium={value} WHERE {where}")
                else:
                    sql(f"DELETE FROM image_scan_policies WHERE {where}")


def test_PRIS_03(bench):
    """Keep the exploited count consistent with filtered and paged finding rows."""
    app = application(bench)
    with reports_enabled(bench) as server:
        scan(bench, server, app, [finding("fixture-a", "critical", kev=True),
                                 finding("fixture-b", kev=True), finding("fixture-c", "low")])
        unfiltered, total = report(bench, app)
        wanted = [item["id"] for item in unfiltered["findings"] if item["kev"]]
        check(total == "3" and len(wanted) == 2, "The unfiltered report did not return the three fixture findings")
        check(unfiltered["security"]["exploited_count"] == len(wanted),
              "The exploited count differs from the finding rows")
        combined = []
        for page in (1, 2, 3):
            filtered, count = report(bench, app, severity="critical,high", state="no_fix",
                                     image=IMAGE, per_page=1, page=page)
            check(count == "2", "The finding count did not honor the combined filters before paging")
            combined.extend(item["id"] for item in filtered["findings"])
        check(combined == wanted, "The pages repeated, omitted or reordered a finding")
        searched, count = report(bench, app, search="FIXTURE-ALIAS-FIXTURE-B")
        check(count == "1" and [item["id"] for item in searched["findings"]] == ["fixture-b"],
              "Case-insensitive alias search did not return its matching row")


def test_PRIS_04(bench):
    """Keep a dated ignore active until expiration and exclude an already expired ignore."""
    app = application(bench)
    with reports_enabled(bench) as server:
        scan(bench, server, app, [finding("fixture-active"), finding("fixture-expired")])
        owner = row_id("applications", app)
        bench.step = "Seed one future ignore and one expired ignore"
        for identifier, days in (("fixture-active", 1), ("fixture-expired", -1)):
            sql(f"""INSERT INTO image_scan_ignores
                (uuid, team_id, resource_type, resource_id, vulnerability_id, reason, expires_at,
                 created_at, updated_at)
                VALUES ({quoted(name())}, 0, {quoted(APP)}, {owner}, {quoted(identifier)},
                  'Synthetic report fixture', {quoted(timestamp(days))}, {quoted(timestamp(-2))}, CURRENT_TIMESTAMP)""")
        unfiltered, _ = report(bench, app)
        states = {item["id"]: item for item in unfiltered["findings"]}
        check((states.get("fixture-active", {}).get("ignore") or {}).get("expires_at"),
              "The active ignore did not expose its end date")
        check(states.get("fixture-expired", {}).get("state") == "no_fix",
              "The expired ignore still changed the finding state")
        filtered, total = report(bench, app, state="ignored")
        check(total == "1" and [item["id"] for item in filtered["findings"]] == ["fixture-active"],
              "The ignored filter did not exclude the expired entry")


def fleet(bench, **params):
    bench.step = "Read the team image report list"
    response = bench.http.get("vulnerabilities?" + urlencode(params))
    check(response.status_code == 200, f"Expected HTTP 200 from the fleet report, got {response.status_code}")
    return response.json()


def test_PRIS_05(bench):
    """Keep the report with the moved application and leave its clone and deletion without history."""
    app = application(bench)
    route = f"applications/{app}"
    with reports_enabled(bench) as server:
        original = scan(bench, server, app, [finding("fixture-move")])
        project = bench.project()
        bench.step = "Move the application to another project environment"
        env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
        bench.api("POST", route + "/move", 200, {"environment_uuid": env})
        check(ids(report(bench, app)[0]) == [original], "The move changed the current image report")
        moved = next((row for row in fleet(bench) if row["uuid"] == app), None)
        check(moved and moved["environment_uuid"] == env and moved["project_uuid"] == project,
              "The fleet report uses the old location after the move")

        bench.step = "Clone the configuration without volume data"
        destination = bench.api("GET", f"servers/{bench.server}/destinations")[0]["uuid"]
        clone = bench.api("POST", route + "/clone", 201,
                          {"destination_uuid": destination, "name": name(), "clone_volumes": False})["uuid"]
        check(not report(bench, clone)[0]["images"], "The clone inherited a scan that never ran for it")
        bench.step = "Delete the original application"
        bench.api("DELETE", route)
        bench.api("GET", route + "/vulnerabilities", 404)
        check(all(row["uuid"] != app for row in fleet(bench)), "The deleted application remains in the fleet report")


def fixture_registry(bench):
    bench.step = "Make the small fixture image available in the local registry"
    if inspect("fixture-registry") is None:
        run("docker", "run", "-d", "--name", "fixture-registry", "-p", "127.0.0.1:5000:5000",
            "registry:2.8.3", timeout=100, failure="Could not start the local fixture registry")

    def available():
        try:
            return httpx.get("http://127.0.0.1:5000/v2/", timeout=2, trust_env=False).status_code == 200
        except httpx.TransportError:
            return False

    wait(available, "the local fixture registry", 30)
    try:
        manifest = httpx.get("http://127.0.0.1:5000/v2/testbench/manifests/1", timeout=3, trust_env=False)
        if manifest.status_code == 200:
            return
    except httpx.TransportError:
        raise CheckFailed("Could not read the local fixture registry manifest") from None
    run("docker", "build", "-t", IMAGE, "fixtures", timeout=100, failure="Could not build the small fixture image")
    run("docker", "push", IMAGE, failure="Could not push the fixture image to the local registry")


def deploy(bench, app, previous=None):
    deployment = queue(bench, app)
    bench.step = "Wait for the fixture deployment"

    def finished():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        check(status in ("queued", "in_progress", "finished"), "The fixture deployment did not finish")
        return status == "finished"

    wait(finished, "a finished fixture deployment", 100)
    bench.step = "Read the running fixture image"

    def read():
        running = containers(app)
        row = inspect(running[0]) if len(running) == 1 else None
        if row and row["State"]["Running"] and row["Id"] != previous:
            return row
        return None

    return wait(read, "one running fixture container", 45), deployment


def test_PRIS_06(bench):
    """Use the report for the new digest-pinned local image instead of an older scan."""
    fixture_registry(bench)
    app = application(bench, is_image_scan_enabled=False, health_check_enabled=True, health_check_port=8080,
                      health_check_host="127.0.0.1", health_check_path="/", health_check_interval=1,
                      health_check_retries=30, health_check_timeout=3, health_check_start_period=0)
    first, first_release = deploy(bench, app)
    bench.step = "Publish a second version of the fixture"
    reference = REPO + ":" + name()
    run("docker", "build", "-t", reference, "-", data=f"FROM {IMAGE}\nENV FIXTURE_PREFIX=second\n",
        timeout=100, failure="Could not build the second fixture image")
    run("docker", "push", reference, failure="Could not publish the second fixture image")
    digest_ref = run("docker", "image", "inspect", "--format", "{{index .RepoDigests 0}}", reference,
                     failure="Could not read the second fixture digest")
    digest = digest_ref.partition("@")[2]
    check(digest.startswith("sha256:"), "The second fixture image did not have a registry digest")
    bench.step = "Deploy the second fixture by registry digest"
    bench.api("PATCH", f"applications/{app}", 200, {"docker_registry_image_tag": digest.replace(":", "-", 1)})
    second, second_release = deploy(bench, app, previous=first["Id"])
    check(second["Image"] != first["Image"] and second["Config"]["Image"] == digest_ref,
          "The digest-pinned release did not run the second registry image")

    with reports_enabled(bench) as server:
        scan(bench, server, app, [finding("fixture-old")], image_id=first["Image"], deployment=first_release)
        current = scan(bench, server, app, [finding("fixture-new")], image=digest_ref, image_id=second["Image"],
                       repo_digest=digest, deployment=second_release, age=-1)
        bench.step = "Enable report reads for the deployed application"
        bench.api("PATCH", f"applications/{app}", 200, {"is_image_scan_enabled": True})
        row, _ = report(bench, app)
        check(ids(row) == [current], "An older deployment's newer scan displaced the running image report")
        check(row["images"][0]["image_ref"] == digest_ref, "The report does not name the running digest-pinned image")


def test_PRIS_07(bench):
    """Count one stored report for a Compose application whose two parts share an image."""
    app = application(bench)
    with reports_enabled(bench) as server:
        owner = row_id("applications", app)
        yaml = f"services:\n  front:\n    image: {IMAGE}\n  back:\n    image: {IMAGE}\n"
        bench.step = "Seed the Compose application configuration for report evaluation"
        sql(f"UPDATE applications SET build_pack='dockercompose', docker_compose_raw={quoted(yaml)}, "
            f"docker_compose={quoted(yaml)} WHERE id={owner}")
        expected = scan(bench, server, app, [finding("fixture-shared", kev=True)])
        row, _ = report(bench, app)
        check(ids(row) == [expected] and len(row["findings"]) == 1,
              "The shared image was counted more than once in the application report")
        check(row["security"]["check_reason"] != "images_unchecked",
              "The second use of the same image was treated as a missing report")
