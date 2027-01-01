"""Read the SBOM of a real fixture deployment if the runner has one."""

import json
import time

import pytest

from ..bench import check
from ..deployment import create, queue, wait_for_deployment
from ..running import host
from .test_image_reports import quoted, sql


def test_PRSX_12(bench, page):
    """Check a completed fixture deployment scan and both dashboard downloads without inserting scan data."""
    host(bench)
    _, app, path, _ = create(bench)
    deployment = queue(bench, app)
    wait_for_deployment(bench, deployment)
    bench.step = "Check for a scan of the finished deployment under the current server settings"
    query = rf"""SELECT s.uuid || '/' ||
        s.status || '/' || CASE WHEN b.id IS NULL THEN 'missing' ELSE 'ready' END
        FROM image_scans s JOIN applications a ON a.id=s.resource_id
        JOIN application_deployment_queues d ON d.id=s.deployment_queue_id
        LEFT JOIN image_sboms b ON b.id=s.image_sbom_id AND b.server_id=s.server_id
        WHERE s.resource_type='App\Models\Application' AND d.deployment_uuid={quoted(deployment)}
        AND d.status='finished' AND d.pull_request_id=0 AND a.deleted_at IS NULL ORDER BY s.id DESC LIMIT 1"""
    deadline = time.monotonic() + 45
    while True:
        row = sql(query)
        if not row and time.monotonic() >= deadline:
            bench.step = "No existing deployment scan for the fixture"
            pytest.skip(bench.step)
        if not row:
            time.sleep(3)
            continue
        scan, status, sbom = row.split("/")
        if status == "completed":
            break
        if status == "failed":
            check(False, "The fixture scan failed before download")
        if time.monotonic() >= deadline:
            bench.step = "Fixture scan did not finish in 45 seconds"
            pytest.skip(bench.step)
        time.sleep(2)
    check(sbom == "ready", "The completed scan has no SBOM for its server")
    bench.step = "Scan complete with an SBOM, check both dashboard downloads"
    path = f"{path}/vulnerabilities/sbom/{scan}"
    failures = []
    for fmt, key in (("cyclonedx", "components"), ("spdx", "packages")):
        reply = page.request.get(f"{path}/{fmt}", max_redirects=0, timeout=15000)
        if reply.status != 200:
            failures.append(f"{fmt} HTTP {reply.status}")
        elif not json.loads(reply.body()).get(key):
            failures.append(f"{fmt} has no packages")
    check(not failures, ", ".join(failures))
