"""Check which resources a user can find and the byte counts shown in backup history."""

import json
from decimal import Decimal

from ..bench import check
from ..deployment import encoded
from .test_runtime_mcp_rows import _postgres, _runs
from .test_schedules import _backup
from .test_status import _app, _location


def _names(bench, resource, create):
    where = _location(bench)
    labels = ("MÄRZ-api", "März-web", "Mai-test")
    fixtures = {create(where | {"name": label}): label for label in labels}
    for term, expected in (("m", labels), ("märz", labels[:2])):
        bench.step = f"Filter {resource} by name {term} in the new project"
        response = bench.http.get(resource, params=dict(project_uuid=where["project_uuid"], name=term,
                                                       per_page=10, page=1))
        check(response.status_code == 200, f"{resource} name={term} HTTP {response.status_code}")
        total = response.headers.get("X-Total-Count", "")
        rows = response.json()
        # Use labels from this test only. Never print another resource or its data.
        found = sorted(fixtures.get(row["uuid"], "other") for row in rows)
        count = total if total.isdecimal() else "missing"
        check(found == sorted(expected) and count == str(len(expected)),
              f"{resource} name={term} total={count} rows={found}, expected {len(expected)} {list(expected)}")
        check(all(row["name"] == fixtures[row["uuid"]] for row in rows), "Resource name changed before filtering")


def test_PRSX_73(bench):
    """Find both MÄRZ and März applications through the lowercase name filter."""
    _names(bench, "applications", lambda where: _app(bench, where).split("/")[-1])


def test_PRSX_74(bench):
    """Find both MÄRZ and März databases through the lowercase name filter."""
    _names(bench, "databases", lambda where: _postgres(bench, where))


def test_PRSX_75(bench):
    """Find both MÄRZ and März Compose services through the lowercase name filter."""
    compose = encoded("services:\n  web:\n    image: nginx:1.29.4-alpine\n")

    def service(where):
        bench.step = "Save a stopped Compose service"
        return bench.api("POST", "services", 201, where | {"docker_compose_raw": compose})["uuid"]

    _names(bench, "services", service)


def test_PRSX_76(bench):
    """Keep distinct backup byte counts one byte apart at the double precision boundary."""
    db = _postgres(bench, _location(bench))
    schedule = _backup(bench, "databases/" + db, enabled=False)
    sizes = [2**53, 2**53 + 1]
    ids = _runs(bench, schedule, [str(n) for n in sizes])
    bench.step = "Read exact JSON numbers from the database backup execution list"
    response = bench.http.get(schedule + "/executions")
    check(response.status_code == 200, f"Backup executions HTTP {response.status_code}")
    rows = json.loads(response.content, parse_float=Decimal)
    check([r["uuid"] for r in rows] == ids[::-1], f"Expected two backup executions newest first, got {len(rows)}")
    for row, expected in zip(rows, reversed(sizes), strict=True):
        actual = row["size"]
        if isinstance(actual, str) and actual.isdecimal():
            actual = int(actual)
        check(type(actual) in (int, Decimal), f"Backup size is {type(actual).__name__}, expected {expected} bytes")
        check(actual == expected, f"Backup size={actual} bytes, expected {expected} bytes")
