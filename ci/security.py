"""Check fixed policies on an isolated, seeded Coolify runner. No raw output is retained."""
import gzip
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from contextlib import closing
from http.cookies import SimpleCookie
from importlib.metadata import version
from pathlib import Path


class PolicyMismatch(Exception):
    """Only constant descriptions of failed requirements belong in a report."""


def require(condition, detail):
    if not condition:
        raise PolicyMismatch(detail)


def command(*args, data=None):
    return subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          check=True, timeout=90).stdout


def check_versions():
    for line in Path("requirements.txt").read_text().splitlines():
        if line and not line.startswith("#"):
            package, pinned = line.split("==")
            require(version(package) == pinned, f"Runner package differs from pin for {package}")


def cookie_policy(headers, now):
    cookies = SimpleCookie()
    for value in headers:
        cookies.load(value)
    # The runner uses plain HTTP. Both backends reserve the base name for HTTPS.
    require("bench_session_http" in cookies, "HTTP session cookie missing on login page")
    cookie = cookies["bench_session_http"]
    require(cookie["httponly"], "Expected HttpOnly")
    require(cookie["samesite"].lower() == "lax", "Expected SameSite=Lax")
    require(cookie["path"] == "/", "Expected root cookie path")
    if cookie["max-age"]:
        seconds = int(cookie["max-age"])
    else:
        from email.utils import parsedate_to_datetime
        require(cookie["expires"], "Session cookie lacks an expiry")
        seconds = parsedate_to_datetime(cookie["expires"]).timestamp() - now
    require(abs(seconds - 17 * 60) <= 15, "Cookie expiry differs from configured 17 minutes")


def check_cookie():
    import httpx
    from tests.bench import BASE
    response = httpx.get(BASE + "/login", timeout=20, trust_env=False)
    response.raise_for_status()
    cookie_policy(response.headers.get_list("set-cookie"), time.time())


def check_logs(reader):
    logs = subprocess.check_output(["docker", "logs", "coolify"], stderr=subprocess.STDOUT, timeout=30)
    require(logs.strip(), "No container logs available for the redaction check")
    secret = reader.split("|", 1)[1].encode()
    require(secret not in logs, "The disposable read token appeared in container logs")


def sqlite_query(sql):
    # Read a consistent copy, including any committed WAL changes, using Coolify's backup CLI.
    dump = command("docker", "exec", "coolify", "coolify", "db:dump")
    with tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"]) as directory:
        copy = Path(directory) / "copy.sqlite"
        copy.write_bytes(gzip.decompress(dump))
        with closing(sqlite3.connect(copy.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql).fetchall()


def postgres_query(sql, database):
    rows = command("docker", "exec", "coolify-db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                   "-U", "coolify", "-d", database, "-c", sql)
    return [tuple(line.split("|")) for line in rows.decode().splitlines()]


def state(project, reader_id, restored=False):
    # Only public IDs from this fresh instance enter the query. Never select token material.
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", project) or not re.fullmatch(r"[0-9]+", reader_id):
        raise ValueError("Unexpected fixture ID")
    query = f"""
        SELECT CASE WHEN is_registration_enabled IS FALSE THEN 1 ELSE 0 END,
               CASE WHEN is_api_enabled IS TRUE THEN 1 ELSE 0 END,
               (SELECT abilities FROM personal_access_tokens
                 WHERE id={reader_id} AND tokenable_id=0 AND CAST(team_id AS TEXT)='0'),
               (SELECT count(*) FROM audit_events
                 WHERE team_id=0 AND actor_id=0 AND actor_type='api_token'
                   AND event='api.project.updated' AND resource_uuid='{project}')
          FROM instance_settings WHERE id=0
    """
    if os.environ["DATABASE"] == "sqlite":
        rows = sqlite_query(query)
    else:
        rows = postgres_query(query, "bench_restore" if restored else "coolify")
    require(len(rows) == 1, "Expected one instance settings record")
    closed, enabled, permissions, events = rows[0]
    require(int(closed) == 1, "Registration should stay disabled after root seeding")
    require(int(enabled) == 1, "Explicitly enabled API setting was lost")
    require(permissions and json.loads(permissions) == ["read"], "Expected only the saved read permission")
    require(int(events) == 1, "Expected exactly one project rename audit event for the seeded owner")


def restore_copy():
    if os.environ["DATABASE"] == "sqlite":
        from tests.workloads import restart_coolify
        dump = command("docker", "exec", "coolify", "coolify", "db:dump")
        command("docker", "exec", "-i", "coolify", "coolify", "db:restore", data=dump)
        restart_coolify()
    else:
        pg = ("docker", "exec", "coolify-db")
        dump = command(*pg, "pg_dump", "-Fc", "-U", "coolify", "-d", "coolify")
        command(*pg, "createdb", "-U", "coolify", "bench_restore")
        command("docker", "exec", "-i", "coolify-db", "pg_restore", "--exit-on-error",
                "-U", "coolify", "-d", "bench_restore", data=dump)


def run_checks(report):
    from tests.bench import Bench, CheckFailed, name, token
    from tests.workloads import restart_coolify

    results = report["results"]

    def check(label, action):
        try:
            action()
        except (PolicyMismatch, CheckFailed) as error:
            results.append(dict(check=label, status="failed", detail=str(error)))
        except Exception as error:
            results.append(dict(check=label, status="blocked", detail=type(error).__name__))
        else:
            results.append(dict(check=label, status="passed"))

    check("Runner package pins", check_versions)
    report["stage"] = "Wait for seeded Coolify"
    bench = Bench()
    with closing(bench.http):
        bench.start()
        check("Session cookie", check_cookie)
        report["stage"] = "Create read role and rename a project"
        reader = token("read")
        project = bench.project()
        bench.api("PATCH", "projects/" + project, 201, {"name": name()})
        bench.api("GET", "projects", bearer=reader)
        reader_id = reader.split("|", 1)[0]
        check("Seed policy, saved permissions and rename audit", lambda: state(project, reader_id))
        report["stage"] = "Restart Coolify"
        restart_coolify()
        check("Policy, permissions and audit after restart", lambda: state(project, reader_id))
        check("Session cookie after restart", check_cookie)
        report["stage"] = "Back up and restore settings"
        restore_copy()
        check("Policy, permissions and audit after restore", lambda: state(project, reader_id, True))
        check("Container log redaction", lambda: check_logs(reader))
        report["stage"] = "Complete"


def encrypt(report, recipient):
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]{68}", recipient):
        raise ValueError("Expected a single dedicated Ed25519 recipient")
    body = json.dumps(report, indent=2).encode()
    # Pad reports to a common size. No plaintext report file, stdout or Actions output.
    return command("age", "-r", recipient, data=body.ljust(8191) + b"\n")


def main():
    env = os.environ
    if (env.get("GITHUB_ACTIONS"), env.get("RUNNER_ENVIRONMENT"), env.get("PRIVATE_CHECKS")) != (
            "true", "github-hosted", "true"):
        raise SystemExit(1)
    results = []
    report = dict(profile=env["PROFILE"], image=env["DIGEST"], revision=env["GITHUB_SHA"],
                  run=env["GITHUB_RUN_ID"], stage="Runner preparation", results=results)
    try:
        if env["PREPARED"] != "yes":
            raise RuntimeError("Setup failed")
        run_checks(report)
    except Exception as error:
        results.append(dict(check=report["stage"], status="blocked", detail=type(error).__name__))
    passed = len(results) == 7 and all(row["status"] == "passed" for row in results)
    encrypted = encrypt(report, Path("ci/reports.pub").read_text().strip())
    if not encrypted.startswith(b"age-encryption.org/v1\n"):
        raise SystemExit(1)
    with (Path(env["RUNNER_TEMP"]) / f"{env['PROFILE']}.age").open("xb") as output:
        output.write(encrypted)
    with open(env["GITHUB_OUTPUT"], "a") as output:
        print(f"{env['PROFILE']}={'ok' if passed else 'review'}", file=output)


if __name__ == "__main__":
    main()
