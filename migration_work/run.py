"""One disposable installation per job. Only fixed labels, counts, states and dates leave the runner."""
import os
import re
import signal
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from traceback import extract_tb
from types import SimpleNamespace

from ci.images import IMAGE, PHP_VERSION
from tests.bench import Bench, CheckFailed, check, docker, wait
from .cases import CASES


class Deadline(BaseException):
    pass


def expired(*_):
    raise Deadline()


class Report:
    def __init__(self):
        self.step = "startup"
        self.notes = []
        self.failed = False

    def count(self, key, number):
        self.notes.append(f"{key}={int(number)}")

    def state(self, key, value):
        known = {"queued", "pending", "enqueued", "claimed", "running", "in_progress", "in progress", "success",
                 "finished", "failed", "skipped", "cancelled", "canceled", "missing",
                 "error", "killed", "closed", "waiting_for_approval"}
        self.notes.append(key + "=" + (value if value in known else "other"))

    def timestamp(self, key, value):
        if value is None:
            self.notes.append(key + "=null")
        elif isinstance(value, str) and re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)?", value):
            self.notes.append(key + "=" + value.replace(" ", "T"))
        else:
            self.expect(False, key + "=invalid")

    def expect(self, condition, label):
        if not condition:
            self.failed = True
            self.notes.append(label)

    def error(self, exc):
        # Never print exception text, URLs, request data, Docker output or tracebacks.
        frames = [f for f in extract_tb(exc.__traceback__) if Path(f.filename).parent.name == "migration_work"]
        line = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}" if frames else "startup"
        kind = "timeout" if isinstance(exc, (Deadline, subprocess.TimeoutExpired)) else (
            "check" if isinstance(exc, CheckFailed) else "error")
        self.expect(False, f"{self.step} {kind} {line}")

    def write(self, phase, status):
        path = Path(os.environ["RUNNER_TEMP"]) / ("migration-" + phase)
        path.write_text(" ".join([status, *self.notes]) + "\n")


def change_image(bench, php):
    # backend/README.md and scripts/upgrade-test replace()/forward(). The production
    # entrypoint runs migrate, start:seeder and app:init against the existing database.
    digest = os.environ["DIGEST" if php else "GO_DIGEST"]
    check(re.fullmatch(r"sha256:[0-9a-f]{64}", digest), "Invalid digest")
    subprocess.run(["sudo", "env", "DIGEST=" + digest, "docker", "compose", "--env-file",
                    "/data/coolify/source/.env", "-f", "ci/compose.yml", "--profile", "postgres",
                    "up", "-d", "--no-deps", "--pull", "never", "--wait", "--wait-timeout", "70", "coolify"],
                   check=True, timeout=85, capture_output=True)
    check(docker("inspect", "coolify", "-f", "{{.Config.Image}}") == IMAGE + "@" + digest, "Wrong image")
    check(docker("exec", "coolify", "printenv", "DB_CONNECTION") == "pgsql", "Wrong database")
    bench.php = php
    os.environ["CLUSTER"] = "php" if php else "migration"


def startup(bench):
    if bench.php:
        check(bench.api("GET", "version") == PHP_VERSION, "Wrong PHP version")
        status = docker("exec", "coolify", "php", "artisan", "migrate:status", "--no-ansi")
        check("Pending" not in status, "Pending migrations")
        return

    def initialized():
        logs = docker("logs", "coolify", logs=True)
        for i in (1, 2, 3):
            check(f"Step {i} of 3 failed" not in logs, "Go initialization failed")
        return all(f"Step {i} of 3 is complete" in logs for i in (1, 2, 3))

    wait(initialized, "Go initialization", 55)
    wait(lambda: any(n["state"] == "running" for n in bench.api("GET", "workers")["nodes"]), "Go worker")


def stores():
    return docker("inspect", "-f", "{{.Id}} {{.State.StartedAt}}", "coolify-db", "coolify-redis")


def main(case_id):
    check(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
          "Disposable hosted runner required")
    endpoint = os.environ.get("DOCKER_HOST") or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    check(endpoint == "unix:///var/run/docker.sock", "Local Docker required")
    case = CASES[case_id]
    signal.signal(signal.SIGALRM, expired)
    bench, data = Bench(), SimpleNamespace(after_switch=ExitStack(), resources=ExitStack())
    failed = False
    prepared = False
    try:
        for phase, budget in (("PHP", 110), ("Go", 130), ("return-PHP", 110)):
            report = Report()
            if phase != "PHP" and not prepared:
                report.write(phase, "BLOCKED PHP fixture incomplete")
                continue
            try:
                signal.alarm(budget)
                if phase == "PHP":
                    bench.start()
                    bench.prepare_server()
                    original = stores()
                else:
                    report.step = "replace Coolify"
                    with data.after_switch:
                        change_image(bench, php=phase == "return-PHP")
                    report.expect(stores() == original, "postgres-or-redis-restarted")
                    report.step = "initialize image"
                    startup(bench)
                report.step = "case"
                case(bench, data, phase, report)
                if phase == "PHP":
                    prepared = True
            except (Deadline, Exception) as exc:
                report.error(exc)
            finally:
                signal.alarm(0)
            report.write(phase, "FAIL" if report.failed else "PASS")
            failed |= report.failed
    finally:
        data.after_switch.close()
        data.resources.close()
        bench.http.close()
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1]))
