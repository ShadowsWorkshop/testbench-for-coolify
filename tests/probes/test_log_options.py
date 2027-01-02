"""Check documented log filtering and SQLite restore behavior."""

from contextlib import closing
import gzip
import re
import sqlite3
import subprocess
from uuid import uuid4

import pytest

from ..bench import CheckFailed, check, docker, name, wait
from ..running import host

SQLITE_IMAGE = "peakimages/sqlite:3.55.0-v0.4.0"
REDIS_IMAGE = "redis:7.4.7-alpine"


def _start(bench, engine, image, **fields):
    server = host(bench)
    project = bench.project()
    bench.step = f"Create and start a standalone {engine} database"
    uuid = bench.api("POST", f"databases/{engine}", 201, {
        "project_uuid": project, "environment_name": "production", "server_uuid": server,
        "name": name(), "image": image, **fields,
    })["uuid"]
    route = "databases/" + uuid
    bench.api("POST", route + "/start", 200, {})
    wait(lambda: bench.api("GET", route)["status"].startswith("running"), "the running database status", 45)
    return route, uuid


def _sqlite(container, filename, sql):
    try:
        return docker("exec", container, "sqlite3", "-bail", "/var/lib/sqlite/" + filename, sql)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        raise CheckFailed("The SQLite fixture command failed") from None


def test_PRTE_11(bench):
    """Restore an uploaded SQLite backup into the file named in the backup."""
    route, container = _start(bench, "sqlite", SQLITE_IMAGE, sqlite_databases="first.db,second.db")
    table = "CREATE TABLE probe (marker TEXT NOT NULL)"
    query = "SELECT marker FROM probe"
    bench.step = "Write distinct rows into the two configured SQLite files"
    for filename, marker in (("first.db", "first-before"), ("second.db", "second-before")):
        _sqlite(container, filename, f"{table}; INSERT INTO probe VALUES ('{marker}')")
        check(_sqlite(container, filename, query) == marker, "The initial SQLite row is missing")

    bench.step = "Upload a backup whose filename identifies the second database"
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(f"{table}; INSERT INTO probe VALUES ('restored')")
        payload = gzip.compress(db.serialize())
    upload_id = str(uuid4())
    response = bench.http.post(route + "/imports/uploads", data={"upload_id": upload_id},
                               files={"file": ("sqlite-backup-second.db-fixture.gz", payload, "application/gzip")})
    check(response.status_code == 201, f"SQLite backup upload returned HTTP {response.status_code}")

    bench.step = "Restore the upload using the documented default target"
    job = bench.api("POST", route + "/imports", 202, {"source": "upload", "upload_id": upload_id})["id"]

    def terminal():
        state = bench.api("GET", f"{route}/imports/{job}")
        return None if state["status"] in {"queued", "pending", "running", "in_progress"} else state

    result = wait(terminal, "the SQLite restore result", 35)
    reason = " ".join(str(result.get("output") or "no output").split())[-160:]
    check(result["status"] == "finished", f"The SQLite restore ended as {result['status']}: {reason}")
    bench.step = "Read both database files and check which one changed"
    first = _sqlite(container, "first.db", query)
    second = _sqlite(container, "second.db", query)
    check((first, second) == ("first-before", "restored"),
          "The restore overwrote the first SQLite file instead of the named second file"
          if (first, second) == ("restored", "second-before")
          else "The SQLite restore did not preserve the first file and update the second file")


def test_PRTE_12(bench):
    """Reject a log end date with an invalid calendar month."""
    if bench.php:
        pytest.skip("The PHP tag does not document the since or until options on the database logs API")
    route, _ = _start(bench, "redis", REDIS_IMAGE)
    endpoint = route + "/logs"
    bench.step = "Read the original database log with timestamps and a large line limit"
    response = bench.http.get(endpoint, params={"lines": 10000, "show_timestamps": "true"})
    check(response.status_code == 200, f"The unfiltered log request returned HTTP {response.status_code}")
    original = response.json().get("logs", "")
    check("ready to accept connections" in original.lower(), "The unfiltered log is missing the Redis startup line")
    check(re.search(r"(?m)^\d{4}-\d{2}-\d{2}T", original), "The requested log timestamp is missing")

    bench.step = "Read a valid time range with no container log lines"
    empty = bench.http.get(endpoint, params={"since": "2000-01-01T00:00:00Z",
                                             "until": "2000-01-02T00:00:00Z", "lines": 2})
    check(empty.status_code == 200 and empty.json().get("logs") == "", "A valid empty time range did not return empty logs")

    bench.step = "Request logs with a syntactically shaped but invalid end date"
    bad = bench.http.get(endpoint, params={"until": "2026-13-01T00:00:00Z", "lines": 2})
    check(bad.status_code in {400, 422},
          "The logs API accepted an invalid calendar date" if bad.status_code == 200
          else f"The logs API returned HTTP {bad.status_code} for an invalid calendar date")
