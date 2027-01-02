"""Check that retiring a server key removes all of its authorized entries."""

from ipaddress import ip_address
from pathlib import Path
from subprocess import CalledProcessError, DEVNULL, TimeoutExpired, check_output
from tempfile import TemporaryDirectory

from ..bench import CheckFailed, check, name, wait
from ..running import host
from .test_image_reports import run


AUTHORIZED = "/root/.ssh/authorized_keys"


def _authorized():
    try:
        return check_output(["sudo", "-n", "cat", AUTHORIZED], stderr=DEVNULL, timeout=5).decode()
    except (CalledProcessError, OSError, TimeoutExpired, UnicodeError):
        raise CheckFailed("Actual: the runner could not read its authorized keys") from None


def _write_authorized(value, *, append=False):
    args = ["-a"] if append else []
    run("sudo", "-n", "tee", *args, AUTHORIZED, data=value, timeout=5,
        failure="Actual: the runner could not update its authorized keys")


def _runner_address():
    rows = run("docker", "exec", "coolify", "getent", "hosts", "host.docker.internal", timeout=5,
               failure="Actual: the runner host alias did not resolve from Coolify").splitlines()
    addresses = {ip_address(row.split()[0]) for row in rows if row.split()}
    ipv4 = [address for address in addresses if address.version == 4 and address.is_private]
    check(len(ipv4) == 1, "Actual: the runner host alias did not resolve to one private IPv4 address")
    return str(ipv4[0])


def test_PRPH_10(bench):
    """Revoke both space-separated and tab-separated entries for the same key."""
    host(bench)
    bench.step = "Create a disposable SSH key for a second record of the runner host"
    with TemporaryDirectory() as directory:
        key = Path(directory) / "retirement"
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "retirement-check", "-f", str(key),
            timeout=5, failure="Actual: the runner could not generate the disposable SSH key")
        kind, value, _ = key.with_suffix(".pub").read_text().split()
        key_id = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": key.read_text()})["uuid"]
    server = bench.api("POST", "servers", 201, {
        "name": name(), "ip": _runner_address(), "user": "root", "private_key_uuid": key_id,
        "proxy_type": "none", "instant_validate": False,
    })["uuid"]
    route = "servers/" + server
    # Preserve exact file contents, including any comments and blank lines.
    before = _authorized()
    tab_line = f"restrict {kind}\t{value} retirement-tab"
    space_line = f"restrict {kind} {value} retirement-space"
    try:
        bench.step = "Prove that sshd accepts the tab-separated entry"
        _write_authorized("\n" + tab_line + "\n", append=True)
        bench.api("POST", route + "/validate", 201, {})
        wait(lambda: bench.api("GET", route)["settings"]["is_reachable"], "SSH validation with only the tab-separated entry", 25)

        bench.step = "Remove the disposable server record and revoke its key"
        _write_authorized(space_line + "\n", append=True)
        bench.api("DELETE", route + "?remove_ssh_key=true&remove_resources_from_server=false", 200)
        after = _authorized().splitlines()
        check(space_line not in after, "Actual: revocation did not remove the space-separated control entry")
        check([line for line in after if value not in line and line.strip()] ==
              [line for line in before.splitlines() if line.strip()],
              "Actual: revocation changed an unrelated authorized_keys entry")
        check(tab_line not in after, "Expected revocation to remove both entries. Actual: the server was deleted and the tab-separated entry remained authorized.")
    finally:
        _write_authorized(before)
        if bench.http.get(route).status_code == 200:
            bench.api("DELETE", route + "?remove_resources_from_server=false", 200)
        bench.api("DELETE", "security/keys/" + key_id, 200)
