"""Download synthetic reports through the dashboard. Use test_page_sbom_sqlite.py in CI for the browser."""

import json
import secrets

from ..bench import check, name
from ..deployment import create, encoded
from .test_image_reports import APP, quoted, reports_enabled, row_id, scan, sql, timestamp


def _report(bench, server, kind):
    # The shared scan helper starts with an application. Move its single result
    # to the actual owner before the first request for a database or service.
    project, app, _, _ = create(bench)
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    where = dict(project_uuid=project, environment_uuid=env, server_uuid=bench.server, name=name())
    bench.step = "Create the report owner"
    if kind == "database":
        image = "postgres:15.15-alpine"
        uuid = bench.api("POST", "databases/postgresql", 201, where | dict(image=image))["uuid"]
        model, owner = r"App\Models\StandalonePostgresql", row_id("standalone_postgresqls", uuid)
    elif kind == "service":
        image = "nginx:1.29.4-alpine"
        compose = encoded(f"services:\n  web:\n    image: {image}\n")
        uuid = bench.api("POST", "services", 201, where | dict(docker_compose_raw=compose))["uuid"]
        service = row_id("services", uuid)
        model, owner = r"App\Models\ServiceApplication", row_id("service_applications", str(service), "service_id")
    else:
        image = "localhost:5000/testbench:1"
        uuid, model, owner = app, APP, row_id("applications", app)

    image_id = "sha256:" + secrets.token_hex(32)
    report = scan(bench, server, app, [], image=image, image_id=image_id)
    bench.step = "Attach the package list to the completed scan"
    package = name()
    packages = json.dumps([dict(id="p1", name=package, version="1.0", type="apk", licenses=["MIT"])])
    sql(f"""INSERT INTO image_sboms
        (server_id, image_id, platform, packages, packages_truncated, last_used_at)
        VALUES ({server}, {quoted(image_id)}, 'linux/amd64', {quoted(packages)}, FALSE, {quoted(timestamp())})""")
    sbom = row_id("image_sboms", image_id, "image_id")
    sql(f"""UPDATE image_scans SET image_sbom_id={sbom}, resource_type={quoted(model)}, resource_id={owner}
        WHERE uuid={quoted(report)}""")
    resource = f"/project/{project}/environment/{env}/{kind}/{uuid}"
    return f"{resource}/vulnerabilities/sbom/{report}", package


def _download(bench, page, kind):
    failures = []
    with reports_enabled(bench) as server:
        path, package = _report(bench, server, kind)
        for fmt, field, version in (("cyclonedx", "components", "version"), ("spdx", "packages", "versionInfo")):
            bench.step = f"Download the {kind} {fmt} SBOM in the dashboard session"
            reply = page.request.get(f"{path}/{fmt}", max_redirects=0, timeout=15000)
            if reply.status != 200:
                failures.append(f"{fmt} HTTP {reply.status}")
                continue
            try:
                document = json.loads(reply.body())
            except ValueError:
                failures.append(f"{fmt} invalid JSON")
                continue
            rows = document.get(field) if isinstance(document, dict) else None
            if not reply.headers.get("content-disposition", "").startswith("attachment"):
                failures.append(f"{fmt} missing attachment")
            if not isinstance(rows, list) or not any(
                isinstance(row, dict) and row.get("name") == package and row.get(version) == "1.0" for row in rows
            ):
                failures.append(f"{fmt} missing fixture package")
    bench.step = f"Check both {kind} SBOM downloads"
    check(not failures, ", ".join(failures))


def test_PRSX_09(bench, page):
    """Download an application SBOM with the known package in CycloneDX and SPDX."""
    _download(bench, page, "application")


def test_PRSX_10(bench, page):
    """Download a database SBOM with the known package in CycloneDX and SPDX."""
    _download(bench, page, "database")


def test_PRSX_11(bench, page):
    """Download a service component SBOM with the known package in CycloneDX and SPDX."""
    _download(bench, page, "service")
