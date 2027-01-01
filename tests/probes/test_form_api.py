"""Probe API validation separately from the dashboard."""
import json
import re

from ..bench import check, name, wait
from ..deployment import queue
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


def _failure(row, field):
    logs = row.get("logs")
    if isinstance(logs, str):
        try:
            logs = json.loads(logs)
        except ValueError:
            pass
    if isinstance(logs, list):
        logs = "\n".join(str(entry.get("output") or entry.get("message") or "")
                         for entry in logs if isinstance(entry, dict))
    if not isinstance(logs, str) or not logs:
        return "deployment log unavailable"
    patterns = {
        "health_check_retries": (r"retries[^\n]*(?:negative|invalid|must be|greater|less than|minimum)",
                                 "Docker rejected health check retries"),
        "health_check_timeout": (r"timeout[^\n]*(?:negative|invalid|must be|greater|less than|minimum)",
                                 "Docker rejected the health check timeout"),
        "limits_memory_swap": (r"invalid (?:byte |memory )?size[^\n]*plenty|(?:memswap_limit|memory.swap)[^\n]*"
                               r"(?:invalid|cannot|must be|too small|less than)|invalid size",
                               "Docker Compose rejected the swap limit"),
    }
    pattern, label = patterns[field]
    if re.search(pattern, logs, flags=re.IGNORECASE):
        return label
    return "deployment error did not match the option"


def _deploy_with_invalid_option(bench, field, value, baseline):
    server = host(bench)
    project = bench.project()
    environment = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    app = bench.api("POST", "applications/dockerimage", 201, {
        "name": name(), "project_uuid": project, "environment_uuid": environment, "server_uuid": server,
        "docker_registry_image_name": "nginx", "docker_registry_image_tag": "1.29.4-alpine",
        "ports_exposes": "80", "autogenerate_domain": False, "instant_deploy": False,
    })["uuid"]
    route = f"applications/{app}"
    bench.api("PATCH", route, 200, baseline)
    bench.step = f"Patch only {field} with the invalid value"
    reply = bench.http.patch(route, json={field: value})
    check(reply.status_code == 200, f"The API returned HTTP {reply.status_code} before deployment")
    check(str(bench.api("GET", route).get(field)) == str(value), "The API did not keep the invalid option")
    uuid = queue(bench, app)
    bench.step = "Read the next deployment result"

    def terminal():
        row = bench.api("GET", f"deployments/{uuid}")
        return row if row["status"] in ("finished", "failed", "cancelled-by-user") else None

    row = wait(terminal, "a terminal deployment after the API update", 75)
    check(row["status"] != "cancelled-by-user", "The deployment was cancelled")
    check(row["status"] == "finished", f"Deployment failed after the API saved {field} ({_failure(row, field)})")


HTTP_HEALTH = {
    "health_check_enabled": True, "health_check_type": "http", "health_check_host": "127.0.0.1",
    "health_check_path": "/", "health_check_port": 80, "health_check_retries": 3,
    "health_check_timeout": 5,
}


def test_PRPF_14(bench):
    """Deploy an application after the API saves negative health check retries."""
    _deploy_with_invalid_option(bench, "health_check_retries", -1, HTTP_HEALTH)


def test_PRPF_15(bench):
    """Deploy an application after the API saves a negative health check timeout."""
    _deploy_with_invalid_option(bench, "health_check_timeout", -1, HTTP_HEALTH)


def test_PRPF_16(bench):
    """Deploy an application after the API saves an invalid swap limit."""
    _deploy_with_invalid_option(bench, "limits_memory_swap", "plenty",
                                {"health_check_enabled": False, "limits_memory": "256m", "limits_memory_swap": "768m"})
