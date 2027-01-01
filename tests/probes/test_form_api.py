"""Probe API validation separately from the dashboard."""
from ..bench import check
from ..running import host


def test_PRPF_13(bench):
    """Clear the name of a stopped PostgreSQL database without an HTTP 500."""
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    database = bench.api("POST", "databases/postgresql", 201, {
        "project_uuid": project, "environment_uuid": environment, "server_uuid": server,
        "image": "postgres:15.15-alpine", "postgres_db": "bench_initial",
    })["uuid"]
    route = f"databases/{database}"
    bench.step = "PATCH the PostgreSQL database with a null initial database name"
    reply = bench.http.patch(route, json={"postgres_db": None})
    check(reply.status_code in (200, 400, 422), f"Clearing postgres_db returned HTTP {reply.status_code}")
    saved = bench.api("GET", route).get("postgres_db")
    check(isinstance(saved, str) and saved, "The clear left no usable database name")
    if reply.status_code in (400, 422):
        check(saved == "bench_initial", "The refused clear changed the database name")
