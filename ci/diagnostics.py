"""Only publish recognized startup events. Raw container output stays on the runner."""
import json
import os
import re
import subprocess
import time
from pathlib import Path

import sqlite_errors

out = Path("results")
out.mkdir(exist_ok=True)
start = out / "start"
elapsed = int(time.time()) - int(start.read_text()) if start.exists() else 0
logs = subprocess.run(["docker", "logs", "--tail", "2000", "coolify"], text=True,
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
events = re.findall(r"Step [123] of 3 (?:is complete|failed)|Coolify is started\.|"
                    r"Invalid Root User Environment Variables|No SSH key found|"
                    r"database is locked|connection refused|permission denied", logs.stdout)
summary = dict(database=os.environ["DATABASE"], cluster=os.environ["CLUSTER"],
               digest=os.environ["DIGEST"], elapsed=elapsed, events=events[-40:])
(out / "job.json").write_text(json.dumps(summary, indent=2))
if os.environ["DATABASE"] == "sqlite":
    whole = subprocess.run(["docker", "logs", "coolify"], text=True, errors="replace",
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60)
    (out / "sqlite.json").write_text(json.dumps(sqlite_errors.find(whole.stdout), indent=2))
