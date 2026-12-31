"""Name the kind of server error behind an HTTP 500 on the Go version. Never print statements or values."""
import json
import os
import re
import subprocess
from urllib.parse import unquote

import httpx
import pytest

from ..bench import BASE, EMAIL, check, docker, name, wait
from ..running import host


def _kinds(since):
    """Return the error texts of the Coolify log without statements, quoted text, numbers and long words."""
    result = subprocess.run(["docker", "logs", "--since", since, "coolify"], capture_output=True, text=True, timeout=30)
    files = subprocess.run(["docker", "exec", "coolify", "sh", "-c", "tail -qc 30000 storage/logs/*.log 2>/dev/null"],
                           capture_output=True, text=True, timeout=30)
    kinds = []
    for line in (result.stdout + result.stderr + files.stdout).splitlines():
        found = re.search(r'(?:"?(?:error|err|exception)"?\s*[:=]\s*"?|\.ERROR: )(.+)', line)
        if not found and "SQLite cannot run" not in line and "panic" not in line:
            continue
        text = (found[1] if found else line).split(" in: ")[0]
        text = re.sub(r"\\?[\"'`].*?\\?[\"'`]|\d+", "", text)
        words = [word for word in re.findall(r"[A-Za-z_]+", text) if len(word) < 25][:14]
        kinds.append(" ".join(words))
    return list(dict.fromkeys(kinds))[-4:]


def test_PRCE_01(bench):
    """Create a service from a template and name the server error if it fails."""
    server = host(bench)
    project = bench.project()
    bench.step = "Create a stopped service from the Actual Budget template"
    now = subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], capture_output=True, text=True).stdout.strip()
    reply = bench.http.post("services", json=dict(project_uuid=project, environment_name="production",
                                                  server_uuid=server, name=name(), type="actualbudget",
                                                  instant_deploy=False))
    if reply.status_code != 201:
        kinds = _kinds(now)
        check(False, f"HTTP {reply.status_code}. Server error: " + ("; ".join(kinds) or "none in the log"))


READ = r"""
import json, sqlite3, sys
store = sqlite3.connect(sys.argv[1], timeout=10)
rows = store.execute("SELECT key, typeof(value), CAST(value AS BLOB), expires_at IS NULL FROM entries"
                     " WHERE instr(key, 'service-templates-bundle') > 0").fetchall()
if sys.argv[2] == "delete":
    store.execute("DELETE FROM entries WHERE instr(key, 'service-templates-bundle') > 0")
    store.commit()
    print("deleted", len(rows))
    sys.exit()
yes = lambda value: "yes" if value else "no"
def strings(data):
    if not data.startswith(b"a:") or b"{" not in data:
        return None
    rest, out = data[data.index(b"{") + 1:], []
    while rest != b"}":
        parts = rest.split(b":", 2)
        if len(parts) != 3 or parts[0] != b"s" or not parts[1].isdigit():
            return None
        size, body = int(parts[1]), parts[2]
        if body[:1] != b'"' or body[size + 1:size + 3] != b'";':
            return None
        out.append(body[1:size + 1])
        rest = body[size + 3:]
    return dict(zip(out[::2], out[1::2]))
print("keys", len(rows))
for key, kind, value, forever in rows[:3]:
    fields = strings(value)
    try:
        count = len(json.loads(fields[b"json"]))
    except Exception:
        count = "unreadable"
    print("; type", kind if kind in ("text", "blob") else "other", "length", len(value),
          "array header", yes(value.startswith(b"a:2:{")), "NUL", yes(b"\0" in value),
          "strings readable", yes(fields is not None), "templates", count, "no expiry", yes(forever),
          "key ends with file name", yes(key.endswith("service-templates-latest.json")))
"""


def _sqlite_runner(bench):
    """Run only on the disposable runner of the Go version with SQLite."""
    if bench.php or os.environ.get("DATABASE") != "sqlite" or os.environ.get("GITHUB_ACTIONS") != "true":
        pytest.skip("This diagnostic is for the SQLite profile on a runner")
    return host(bench)


def _store(action):
    """Read or delete the template bundle in the runtime store. Print no value."""
    mounts = json.loads(docker("container", "inspect", "coolify"))[0]["Mounts"]
    folder = next((m["Source"] for m in mounts if m["Destination"] == "/var/www/html/storage/app/sqlite"), None)
    check(folder, "No mount for the SQLite folder")
    result = subprocess.run(["sudo", "-n", "python3", "-I", "-c", READ, folder + "/cache.sqlite", action],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        return "store not readable"
    return " ".join(result.stdout.split())


def _create(bench, server, project):
    """Create a stopped template service and return only the status code."""
    return bench.http.post("services", json=dict(project_uuid=project, environment_name="production",
                                                 server_uuid=server, name=name(), type="actualbudget",
                                                 instant_deploy=False)).status_code


def _restart(bench):
    bench.step = "Restart the Coolify container"
    subprocess.run(["docker", "restart", "coolify"], check=True, capture_output=True, timeout=90)

    def answers():
        try:
            return bench.http.get("version").status_code == 200
        except httpx.HTTPError:
            return False

    wait(answers, "the API after the restart", 120)


def test_PRCE_02(bench):
    """Report whether the template file exists and is valid."""
    _sqlite_runner(bench)
    bench.step = "Read the template file"
    result = subprocess.run(["docker", "exec", "coolify", "cat", "templates/service-templates-latest.json"],
                            capture_output=True, timeout=30)
    try:
        count = len(json.loads(result.stdout))
    except ValueError:
        count = None
    check(False, f"Facts: file exists {'yes' if result.returncode == 0 else 'no'}, valid JSON "
                 f"{'yes' if count is not None else 'no'}, templates {count}")


def test_PRCE_03(bench):
    """Describe the template bundle in the runtime store."""
    _sqlite_runner(bench)
    bench.step = "Read the runtime store"
    check(False, "Facts: " + _store("read"))


def test_PRCE_04(bench):
    """Name the error that the web server logs for a failed tag page."""
    server = _sqlite_runner(bench)
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    tag = name()
    bench.api("POST", "databases/postgresql", 201, dict(
        project_uuid=project, environment_uuid=env, server_uuid=server, name=name(),
        image="postgres:15.15-alpine", tags=[tag]))
    bench.step = "Sign in without a browser"
    with httpx.Client(base_url=BASE, timeout=30) as web:
        web.get("/login")
        headers = {"X-XSRF-TOKEN": unquote(web.cookies.get("XSRF-TOKEN") or "")}
        login = web.post("/login", data={"email": EMAIL, "password": os.environ["BENCH_PASSWORD"]},
                         headers=headers)
        bench.step = "Open the tag page"
        now = subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], capture_output=True, text=True).stdout.strip()
        page = web.get(f"/tags/{tag}")
    result = subprocess.run(["docker", "logs", "--since", now, "coolify"], capture_output=True, text=True,
                            timeout=30)
    errors = []
    for line in (result.stdout + result.stderr).splitlines():
        found = re.search(r"(?:web: GET \S+: |panic: )(.*)", line)
        if found:
            text = re.sub(r"\\?[\"'`].*?\\?[\"'`]|\S*[/@]\S*|\d+", "", found[1].split(" in: ")[0])
            errors.append(" ".join([w for w in re.findall(r"[A-Za-z_]+", text) if len(w) < 25][:20]))
    check(False, f"Facts: login {login.status_code}, page {page.status_code}, logged error: "
                 + ("; ".join(list(dict.fromkeys(errors))[-3:]) or "none"))


def test_PRCE_05(bench):
    """Report whether a restart or deleting the stored bundle repairs template creation."""
    server = _sqlite_runner(bench)
    project = bench.project()
    bench.step = "Create a template service"
    before = _create(bench, server, project)
    _restart(bench)
    bench.step = "Create a template service after the restart"
    restarted = _create(bench, server, project)
    bench.step = "Delete the stored template bundle"
    deleted = _store("delete")
    bench.step = "Create a template service without the stored bundle"
    without = _create(bench, server, project)
    check(False, f"Facts: before {before}, after restart {restarted}, {deleted}, without bundle {without}")
