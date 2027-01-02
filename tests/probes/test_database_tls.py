"""Check verified connections to standalone databases after a settings change."""

import os
import subprocess
from ipaddress import IPv4Address
from time import monotonic
from urllib.parse import parse_qs

from ..bench import check, wait
from ..running import inspect
from .test_running_engines import IMAGES, _create, _ui_settings, _url


def _instance_sql(sql):
    # The instance public IPv4 field has no public write route. Seed only that field.
    if os.environ["DATABASE"] == "sqlite":
        command = ["sudo", "-n", "python3", "-c",
                   "import sqlite3,sys\n"
                   "with sqlite3.connect(sys.argv[1], timeout=3) as db:\n"
                   "    print(db.execute(sys.argv[2]).fetchone()[0])\n",
                   "/data/coolify/sqlite/coolify.sqlite", sql]
    else:
        command = ["docker", "exec", "coolify-db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                   "-U", "coolify", "-d", "coolify", "-c", sql]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        check(False, "The runner could not access the instance IPv4 fixture")
    check(result.returncode == 0, "The runner could not access the instance IPv4 fixture")
    return result.stdout.strip()


def _set_ip(address):
    value = "NULL" if address is None else "'" + (str(IPv4Address(address)) if address else "") + "'"
    check(_instance_sql(f"UPDATE instance_settings SET public_ipv4 = {value} WHERE id = 0 RETURNING 1") == "1",
          "The runner could not save the instance IPv4 fixture")


def _query(url):
    ca = "/etc/ssl/certs/coolify-ca.crt"
    try:
        result = subprocess.run(
            ["docker", "run", "--rm", "--pull=never", "--network", "host",
             # Use the runner's published port while libpq verifies the URL's host.
             "--env", "PGHOSTADDR=127.0.0.1", "--env", "PGCONNECT_TIMEOUT=2", "--mount",
             f"type=bind,src=/data/coolify/ssl/coolify-ca.crt,dst={ca},readonly",
             "--entrypoint", "psql", IMAGES["postgresql"], url, "-XAtq", "-v", "ON_ERROR_STOP=1",
             "-c", "SELECT 1 FROM pg_stat_ssl WHERE pid = pg_backend_pid() AND ssl"],
            capture_output=True, text=True, timeout=5,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    if result.returncode == 0 and result.stdout.strip() == "1":
        return "verified query succeeded"
    if "does not match host name" in result.stderr:
        return "certificate does not match the advertised host"
    return "no verified query result"


def test_PRPH_06(bench):
    """Verify the public PostgreSQL URL after changing the instance IPv4 and restarting."""
    old_ip, new_ip = "127.0.0.1", "127.0.0.2"
    bench.step = "Read the original instance IPv4 setting"
    original = _instance_sql("SELECT COALESCE('ip:' || public_ipv4, 'unset') FROM instance_settings WHERE id = 0")
    check(original == "unset" or original.startswith("ip:"), "The runner could not read the instance IPv4 fixture")
    route, container = _create(bench, "postgresql")
    deadline = monotonic() + 82

    def current_url(address):
        value, parsed = _url(bench, route, True, "postgresql")
        check(parsed.hostname == address, "The public URL does not show the saved instance IPv4")
        check(parse_qs(parsed.query).get("sslmode") == ["verify-full"], "The public URL does not use Verify Full")
        return value

    def running_id():
        row = inspect(container)
        return row["Id"] if row and row["State"]["Running"] else None

    try:
        bench.step = "Set the first instance IPv4 and start PostgreSQL in Verify Full mode"
        _set_ip(old_ip)
        _ui_settings("postgresqls", container, enable_ssl="TRUE", ssl_mode="'verify-full'")
        bench.api("PATCH", route, 200, {"is_public": True, "public_port": 18579})
        bench.api("POST", route + "/start", 200, {})

        bench.step = "Verify an encrypted query through the original public URL"
        before = current_url(old_ip)
        wait(lambda: _query(before) == "verified query succeeded", "a verified query through the original public URL", 37)
        previous = running_id()
        check(previous, "The control query ran but the database container could not be identified")

        bench.step = "Change the instance IPv4 and restart the same database"
        _set_ip(new_ip)
        after = current_url(new_ip)
        bench.api("POST", route + "/restart", 200, {})
        retry_at = monotonic() + 14
        retried = False

        def replaced():
            nonlocal retried
            current = running_id()
            if current and current != previous:
                return True
            if current == previous and not retried and monotonic() >= retry_at:
                # A request immediately after start can be accepted without doing the work (#13176).
                bench.api("POST", route + "/restart", 200, {})
                retried = True
            return False

        wait(replaced, "a replacement PostgreSQL container after the restart", max(1, int(deadline - monotonic()) - 9))

        bench.step = "Verify that PostgreSQL accepts encrypted queries on the new address"
        ca_only = after.replace("sslmode=verify-full", "sslmode=verify-ca", 1)
        wait(lambda: _query(ca_only) == "verified query succeeded", "a CA-verified query through the new address",
             max(1, int(deadline - monotonic())))

        bench.step = "Use the advertised public URL with hostname verification enabled"
        actual = _query(after)
        check(actual == "verified query succeeded", f"Expected a verified query after restart. Actual: {actual}.")
    finally:
        _set_ip(None if original == "unset" else original[3:])
