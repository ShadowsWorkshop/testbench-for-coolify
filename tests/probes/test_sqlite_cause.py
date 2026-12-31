"""Name the kind of server error behind an HTTP 500 on the Go version. Never print statements or values."""
import base64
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
import base64, json, sqlite3, sys
store = sqlite3.connect(sys.argv[1], timeout=10)
where = " WHERE instr(key, 'service-templates-bundle') > 0"
if sys.argv[2] == "delete":
    print(store.execute("DELETE FROM entries" + where).rowcount)
    store.commit()
else:
    for row in store.execute("SELECT CAST(value AS BLOB) FROM entries" + where + " LIMIT 1"):
        print(base64.b64encode(row[0]).decode())
"""
BASE64 = re.compile(r"(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?")


def _go_runner(bench):
    """Run only on a disposable runner of the Go version."""
    if bench.php or os.environ.get("GITHUB_ACTIONS") != "true":
        pytest.skip("This diagnostic is for the Go version on a runner")
    return host(bench)


def _sqlite():
    return os.environ.get("DATABASE") == "sqlite"


def _sqlite_store(action):
    mounts = json.loads(docker("container", "inspect", "coolify"))[0]["Mounts"]
    folder = next((m["Source"] for m in mounts if m["Destination"] == "/var/www/html/storage/app/sqlite"), None)
    check(folder, "No mount for the SQLite folder")
    result = subprocess.run(["sudo", "-n", "python3", "-I", "-c", READ, folder + "/cache.sqlite", action],
                            capture_output=True, timeout=30)
    check(result.returncode == 0, "The runtime store is not readable")
    return result.stdout.strip()


def _redis(number, *arguments):
    # The container has REDISCLI_AUTH, so no password is on the command line.
    result = subprocess.run(["docker", "exec", "coolify-redis", "redis-cli", "--raw", "-n", str(number), *arguments],
                            capture_output=True, timeout=30)
    check(result.returncode == 0 and not result.stdout.startswith((b"NOAUTH", b"ERR", b"WRONG")),
          "Redis is not readable")
    return result.stdout


def _redis_keys():
    return [(number, key) for number in range(4)
            for key in _redis(number, "--scan", "--pattern", "*service-templates-bundle*").decode().split()]


def _bundles():
    """Return the stored bundles of this profile. Never print them."""
    if _sqlite():
        found = _sqlite_store("read")
        return [base64.b64decode(found)] if found else []
    return [_redis(number, "get", key).removesuffix(b"\n") for number, key in _redis_keys()]


def _delete_bundles():
    if _sqlite():
        return int(_sqlite_store("delete"))
    return sum(int(_redis(number, "del", key)) for number, key in _redis_keys())


def _json_field(bundle):
    """Return the text of the json field of a serialized PHP array of texts, or None."""
    found = re.search(rb's:4:"json";s:(\d+):"', bundle)
    return bundle[found.end():found.end() + int(found[1])] if found else None


def _rules(data):
    """Check the templates against the strict rules of parseTemplates. Names of templates are public."""
    try:
        entries = json.loads(data)
        check(isinstance(entries, dict), "not an object")
    except (ValueError, TypeError, AssertionError):
        return "JSON object no"
    broken = {"entry not an object": [], "compose not a text": [], "compose not base64": [],
              "envs not a text or null": [], "envs not base64": []}
    for template, entry in entries.items():
        if entry is None:
            continue
        if not isinstance(entry, dict):
            broken["entry not an object"].append(template)
            continue
        fields = {key.lower(): value for key, value in entry.items()}
        for field in ("compose", "envs"):
            value = fields.get(field)
            if value is None:
                continue
            if not isinstance(value, str):
                broken["compose not a text" if field == "compose" else "envs not a text or null"].append(template)
            elif not BASE64.fullmatch(value.replace("\r", "").replace("\n", "")):
                broken[field + " not base64"].append(template)
    bad = [f"{rule}: {len(names)} ({' '.join(names[:5])})" for rule, names in broken.items() if names]
    return f"templates {len(entries)}, broken rules: {', '.join(bad) or 'none'}"


def _create(bench, server, project):
    """Create a stopped template service and return only the status code."""
    return bench.http.post("services", json=dict(project_uuid=project, environment_name="production",
                                                 server_uuid=server, name=name(), type="actualbudget",
                                                 instant_deploy=False)).status_code


def _container(bench, action):
    bench.step = f"Run docker {action} for the Coolify container"
    subprocess.run(["docker", action, "coolify"], check=True, capture_output=True, timeout=120)


def _answers(bench):
    def answers():
        try:
            return bench.http.get("version").status_code == 200
        except httpx.HTTPError:
            return False

    wait(answers, "the API after the start", 120)


def test_PRCE_02(bench):
    """Check the template file against the strict template rules."""
    _go_runner(bench)
    bench.step = "Read the template file"
    result = subprocess.run(["docker", "exec", "coolify", "cat", "templates/service-templates-latest.json"],
                            capture_output=True, timeout=30)
    check(False, f"Facts: file exists {'yes' if result.returncode == 0 else 'no'}, {_rules(result.stdout)}")


def test_PRCE_03(bench):
    """Check the stored template bundle against the strict template rules."""
    _go_runner(bench)
    bench.step = "Read the stored bundle"
    found = _bundles()
    facts = [f"length {len(bundle)}, {_rules(_json_field(bundle))}" for bundle in found[:3]]
    check(False, f"Facts: bundles {len(found)}. " + "; ".join(facts))


def test_PRCE_04(bench):
    """Name the error that the web server logs for a failed tag page."""
    server = _go_runner(bench)
    project = bench.project()
    env = bench.api("GET", f"projects/{project}/environments")[0]["uuid"]
    tag = name()
    bench.api("POST", "databases/postgresql", 201, dict(
        project_uuid=project, environment_uuid=env, server_uuid=server, name=name(),
        image="postgres:15.15-alpine", tags=[tag]))
    bench.step = "Sign in without a browser"
    cookies = {}
    with httpx.Client(base_url=BASE, timeout=30) as web:
        def call(method, path, **options):
            # Keep the cookies by hand. The client would hold back secure cookies on plain HTTP.
            headers = {"Cookie": "; ".join(f"{key}={value}" for key, value in cookies.items()),
                       "X-XSRF-TOKEN": unquote(cookies.get("XSRF-TOKEN", ""))}
            web.cookies.clear()
            reply = web.request(method, path, headers=headers, **options)
            for line in reply.headers.get_list("set-cookie"):
                key, _, value = line.split(";")[0].partition("=")
                cookies[key] = value
            return reply

        form = call("GET", "/login")
        data = {"email": EMAIL, "password": os.environ["BENCH_PASSWORD"]}
        token = re.search(r'csrf-token"\s+content="([^"]+)"|csrfToken(?:&quot;|")\s*:\s*(?:&quot;|")(\w+)',
                          form.text)
        if token:
            data["_token"] = token[1] or token[2]
        login = call("POST", "/login", data=data)
        bench.step = "Open the tag page"
        now = subprocess.run(["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], capture_output=True, text=True).stdout.strip()
        page = call("GET", f"/tags/{tag}")
    result = subprocess.run(["docker", "logs", "--since", now, "coolify"], capture_output=True, text=True,
                            timeout=30)
    errors = []
    for line in (result.stdout + result.stderr).splitlines():
        found = re.search(r"(?:web: GET \S+: |panic: )(.*)", line)
        if found:
            text = re.sub(r"\\?[\"'`].*?\\?[\"'`]|\S*[/@]\S*|\d+", "", found[1].split(" in: ")[0])
            errors.append(" ".join([w for w in re.findall(r"[A-Za-z_]+", text) if len(w) < 25][:20]))
    check(False, f"Facts: login {login.status_code}, token in page {'yes' if token else 'no'}, XSRF cookie "
                 f"{'yes' if 'XSRF-TOKEN' in cookies else 'no'}, page {page.status_code}, logged error: "
                 + ("; ".join(list(dict.fromkeys(errors))[-3:]) or "none"))


def test_PRCE_05(bench):
    """Report whether a restart or deleting the stored bundle repairs template creation."""
    server = _go_runner(bench)
    project = bench.project()
    bench.step = "Create a template service"
    stored = len(_bundles())
    before = _create(bench, server, project)
    _container(bench, "restart")
    _answers(bench)
    bench.step = "Create a template service after the restart"
    kept = len(_bundles())
    restarted = _create(bench, server, project)
    _container(bench, "stop")
    try:
        bench.step = "Delete the stored template bundle"
        deleted = _delete_bundles()
    finally:
        _container(bench, "start")
    _answers(bench)
    bench.step = "Create a template service without the stored bundle"
    left = len(_bundles())
    without = _create(bench, server, project)
    check(False, f"Facts: bundles {stored}, before {before}, bundles after restart {kept}, after restart "
                 f"{restarted}, deleted {deleted}, bundles after start {left}, without bundle {without}")
