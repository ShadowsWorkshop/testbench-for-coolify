"""SQLite snapshots contain credentials. Keep all bytes in memory and out of test output."""
import gzip
import os
import subprocess

from .bench import check, name
from .deployment import create, deploy, remove, verify
from .workloads import restart_coolify


def snapshot(bench):
    check(os.environ["DATABASE"] == "sqlite", "Recovery requires a SQLite job")
    route = "projects/" + bench.project()
    before = bench.api("GET", route)["name"]
    bench.step = "Dump the live Coolify SQLite database"
    backup = subprocess.check_output(
        ["docker", "exec", "coolify", "coolify", "db:dump"], stderr=subprocess.DEVNULL, timeout=60)
    check(backup.startswith(b"\x1f\x8b"), "Expected a gzip-compressed SQLite backup")
    bench.step = "Confirm a change made after the snapshot"
    after = name()
    bench.api("PATCH", route, 201, {"name": after})
    check(bench.api("GET", route)["name"] == after != before, "Project did not change after backup")
    return route, before, after, backup


def restore(backup):
    return subprocess.run(["docker", "exec", "-i", "coolify", "coolify", "db:restore"],
                          input=backup, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=90)


def test_GO_05(bench):
    route, before, _, backup = snapshot(bench)
    bench.step = "Restore the SQLite snapshot and restart Coolify"
    check(restore(backup).returncode == 0, "Coolify rejected its own SQLite dump")
    restart_coolify()
    bench.step = "Verify the restored project by its original UUID"
    check(bench.api("GET", route)["name"] == before, "Restore did not recover the earlier name")
    project, app, _, marker = create(bench)
    deploy(bench, app)
    remove(bench, project, app, verify(bench, app, marker))
    bench.api("DELETE", route)


def test_GO_06(bench):
    route, _, after, backup = snapshot(bench)
    bench.step = "Reject a damaged SQLite file inside a valid gzip stream"
    data = gzip.decompress(backup)
    check(data.startswith(b"SQLite format 3\x00"), "Dump lacks the SQLite header")
    result = restore(gzip.compress(b"damaged!" + data[8:]))
    check(result.returncode != 0 and b"not a SQLite database" in result.stdout,
          "Expected Coolify to reject the invalid SQLite header")
    bench.step = "Check that the rejected restore preserved the live project"
    check(bench.api("GET", route)["name"] == after, "Rejected restore changed the live database")
    bench.api("DELETE", route)
