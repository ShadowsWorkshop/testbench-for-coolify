"""Name the kind of server error behind an HTTP 500 on the Go version. Never print statements or values."""
import re
import subprocess

from ..bench import check, name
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
