"""Automatic DNS records against a fake Hetzner DNS API on the runner. No request reaches the real provider."""
import subprocess
import tempfile
from pathlib import Path

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..deployment import create
from ..running import IMAGE, host
from ..workloads import restart_coolify

FAKE = "testbench-dns"
CONTROL = "http://127.0.0.1:18463"
ZONE = "example.invalid"
SUBZONE = "sub.example.invalid"
_SETUP = {}

SCRIPT = r'''
import json, re, ssl, threading, time
import http.server as h
from urllib.parse import urlsplit, parse_qs, unquote

lock = threading.Lock()
# The fake answers two zones for each page, so the last zones are only on the third page.
zones = [{"id": i, "name": n, "mode": "primary"} for i, n in enumerate(
    ["pad1.invalid", "pad2.invalid", "pad3.invalid", "pad4.invalid", "example.invalid", "sub.example.invalid"], 1)]
rrsets, lookups, actions, mode = {}, [], {}, {}

class Base(h.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def body(self):
        size = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(size) or b"{}") or {}
        except ValueError:
            return {}

    def send(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def fail(self, status, code):
        self.send(status, {"error": {"code": code, "message": code}})

def names():
    return {z["id"]: z["name"] for z in zones}

class Control(Base):
    def do_GET(self):
        with lock:
            self.send(200, {"lookups": lookups, "limited": mode.get("limited", 0),
                            "slow_over": "until" in mode and time.time() > mode["until"],
                            "rrsets": [{"zone": names()[z], "name": n, "type": t, "records": r}
                                       for (z, n, t), r in rrsets.items()]})

    def do_POST(self):
        data = self.body()
        with lock:
            if self.path == "/seed":
                zone = next(z["id"] for z in zones if z["name"] == data["zone"])
                rrsets[(zone, data["name"], data["type"])] = [{"value": data["value"], "comment": ""}]
            elif self.path == "/mode":
                mode.clear(), mode.update(data)
        self.send(200, {})

class Api(Base):
    def reply(self, status="success"):
        number = len(actions) + 1
        actions[number] = time.time() + (mode.get("slow", 0) if status == "running" else 0)
        self.send(201, {"action": {"id": number, "status": status}})

    def do_GET(self):
        url = urlsplit(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = [unquote(p) for p in url.path.split("/")[2:]]
        if not self.headers.get("Authorization", "").startswith("Bearer fixture-good"):
            return self.fail(401, "unauthorized")
        with lock:
            if parts == ["zones"]:
                page = int(query.get("page", 1))
                more = page + 1 if page * 2 < len(zones) else None
                return self.send(200, {"zones": zones[(page - 1) * 2:page * 2],
                                       "meta": {"pagination": {"next_page": more}}})
            if len(parts) == 3 and parts[1] == "actions":
                done = time.time() >= actions.get(int(parts[2]), 0)
                return self.send(200, {"action": {"id": int(parts[2]), "status": "success" if done else "running"}})
            if len(parts) >= 3 and parts[2] == "rrsets":
                zone = int(parts[1])
                if len(parts) == 5:
                    key = (zone, parts[3], parts[4])
                    if key not in rrsets:
                        return self.fail(404, "not_found")
                    return self.send(200, {"rrset": {"name": key[1], "type": key[2], "ttl": 300,
                                                     "records": rrsets[key]}})
                lookups.append("%s %s" % (query.get("name"), names()[zone]))
                return self.send(200, {"rrsets": [
                    {"name": n, "type": t, "ttl": 300, "records": r} for (z, n, t), r in rrsets.items()
                    if z == zone and n == query.get("name", n) and t == query.get("type", t)]})
        self.fail(404, "not_found")

    def do_POST(self):
        parts = [unquote(p) for p in urlsplit(self.path).path.split("/")[2:]]
        data = self.body()
        if not self.headers.get("Authorization", "").startswith("Bearer fixture-good"):
            return self.fail(401, "unauthorized")
        with lock:
            if len(parts) == 3 and parts[2] == "rrsets":
                if mode.get("limit", 0) > mode.get("limited", 0):
                    mode["limited"] = mode.get("limited", 0) + 1
                    return self.fail(429, "rate_limit_exceeded")
                zone, label, kind = int(parts[1]), data["name"], data["type"]
                present = {t for (z, n, t) in rrsets if z == zone and n == label}
                if kind in present:
                    return self.fail(409, "uniqueness_error")
                # A CNAME cannot stand next to another record of the same name.
                if ("CNAME" in present and kind != "TXT") or (kind == "CNAME" and present - {"TXT"}):
                    return self.fail(422, "invalid_input")
                rrsets[(zone, label, kind)] = data["records"]
                if "slow" in mode:
                    mode["until"] = time.time() + mode["slow"]
                    return self.reply("running")
                return self.reply()
            if len(parts) == 7 and parts[5] == "actions":
                key, action = (int(parts[1]), parts[3], parts[4]), parts[6]
                if action == "add_records":
                    rrsets.setdefault(key, []).extend(data["records"])
                elif key not in rrsets:
                    return self.fail(404, "not_found")
                elif action == "remove_records":
                    gone = {r["value"] for r in data["records"]}
                    rrsets[key] = [r for r in rrsets[key] if r["value"] not in gone]
                    if not rrsets[key]:
                        del rrsets[key]
                else:
                    rrsets[key] = data["records"]
                return self.reply()
        self.fail(404, "not_found")

context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/fake/server.crt", "/fake/server.key")
api = h.ThreadingHTTPServer(("", 443), Api)
api.socket = context.wrap_socket(api.socket, server_side=True)
threading.Thread(target=api.serve_forever, daemon=True).start()
h.ThreadingHTTPServer(("", 8081), Control).serve_forever()
'''


def _openssl(folder, *args):
    subprocess.run(["openssl", *args], cwd=folder, check=True, timeout=30,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _certificates():
    folder = Path(tempfile.mkdtemp())
    (folder / "ext").write_text("subjectAltName=DNS:api.hetzner.cloud\nbasicConstraints=CA:FALSE\n"
                                "extendedKeyUsage=serverAuth\n")
    _openssl(folder, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt",
             "-days", "2", "-subj", "/CN=Testbench CA", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    _openssl(folder, "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key", "-out", "server.csr",
             "-subj", "/CN=api.hetzner.cloud")
    _openssl(folder, "x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
             "-CAcreateserial", "-extfile", "ext", "-out", "server.crt", "-days", "2")
    folder.chmod(0o755)
    (folder / "server.key").chmod(0o644)
    return folder


def _answers(url):
    try:
        return httpx.get(url, timeout=3, trust_env=False).status_code == 200
    except httpx.TransportError:
        return False


def _resolves():
    """The provider name must lead to the fake, or no case may run."""
    try:
        address = docker("container", "inspect", "-f",
                         '{{(index .NetworkSettings.Networks "coolify").IPAddress}}', FAKE)
        rows = docker("exec", "coolify", "getent", "hosts", "api.hetzner.cloud").splitlines()
    except subprocess.CalledProcessError:
        raise CheckFailed("Could not prove that the provider name leads to the fake API") from None
    check(address and {row.split()[0] for row in rows} == {address},
          "The provider name does not lead to the fake API")


def _start(bench):
    host(bench)
    if not _SETUP.get("fake"):
        bench.step = "Start the fake DNS API and trust its test authority"
        folder = _certificates()
        docker("run", "-d", "--name", FAKE, "--restart", "unless-stopped", "--network", "coolify",
               "--network-alias", "api.hetzner.cloud", "-p", "127.0.0.1:18463:8081",
               "-v", f"{folder}:/fake:ro", IMAGE, "python", "-c", SCRIPT)
        wait(lambda: _answers(CONTROL), "the fake provider API", 60)
        docker("exec", "-u", "root", "coolify", "sh", "-c",
               'printf "\\n%s\\n" "$1" >> /etc/ssl/certs/ca-certificates.crt', "sh", (folder / "ca.crt").read_text())
        restart_coolify()
        wait(lambda: _answers("http://127.0.0.1:8000/api/health"), "the Coolify health reply", 120)
        _SETUP["fake"] = True
    _resolves()
    _control("/mode")
    if not _SETUP.get("token"):
        bench.step = "Connect the DNS provider"
        bench.api("POST", "security/integration-tokens", 201, {
            "provider": "hetzner", "name": name(), "token": "fixture-good-dns", "capabilities": ["dns"]})
        _SETUP["token"] = True


def _control(path, **data):
    reply = httpx.post(CONTROL + path, json=data, timeout=10, trust_env=False)
    check(reply.status_code == 200, "The fake provider API refused a control request")


def _state():
    return httpx.get(CONTROL, timeout=10, trust_env=False).json()


def _values(label, kind="A", zone=ZONE):
    return [record["value"] for row in _state()["rrsets"]
            if (row["name"], row["type"], row["zone"]) == (label, kind, zone) for record in row["records"]]


def _app(bench):
    bench.step = "Create an application"
    _, app, _, _ = create(bench)
    return app


def _domains(bench, app, *urls):
    bench.step = "Save the domains"
    bench.api("PATCH", "applications/" + app, 200, {"domains": ",".join(urls), "force_domain_override": True})


def _address(bench, app):
    value = bench.api("GET", f"applications/{app}/dns").get("default_address")
    check(value and "." in value, "Coolify knows no public IPv4 address of the server")
    return value


def _added(bench, label, address, zone=ZONE):
    bench.step = "Wait for the record at the provider"
    wait(lambda: _values(label, zone=zone) == [address], "the DNS record at the provider", 60)


def _removed(bench, label, zone=ZONE):
    bench.step = "Wait for the record to leave the provider"
    wait(lambda: not _values(label, zone=zone), "the removal of the DNS record", 60)


def _recorded(bench, app, hostname):
    """Wait until Coolify has saved the record, not only until the provider has it."""
    wait(lambda: any(record["hostname"] == hostname
                     for row in bench.api("GET", f"applications/{app}/dns")["hostnames"] if row["hostname"] == hostname
                     for record in row.get("records", [])), "the record in Coolify", 60)


def test_PRDN_01(bench):
    """Add records in the right zone of a long zone list, for a sub-zone and for both apex and www."""
    _start(bench)
    app = _app(bench)
    _domains(bench, app, f"http://{SUBZONE}", f"http://www.{SUBZONE}")
    address = _address(bench, app)
    _added(bench, "@", address, SUBZONE)
    _added(bench, "www", address, SUBZONE)
    check(not _values("sub") and not _values("www.sub"), "A record went into the parent zone")


def test_PRDN_02(bench):
    """Change a domain, remove the old record and keep a record that the user made."""
    _start(bench)
    app = _app(bench)
    old, new, mine = name(), name(), name()
    _control("/seed", zone=ZONE, name=mine, type="A", value="198.51.100.7")
    _domains(bench, app, f"http://{old}.{ZONE}")
    address = _address(bench, app)
    _added(bench, old, address)
    _recorded(bench, app, f"{old}.{ZONE}")
    _domains(bench, app, f"http://{new}.{ZONE}")
    _added(bench, new, address)
    _removed(bench, old)
    check(_values(mine) == ["198.51.100.7"], "A record of the user changed")


def test_PRDN_03(bench):
    """Remove a shared record only when the last application stops using the hostname."""
    _start(bench)
    first, second = _app(bench), _app(bench)
    label = name()
    hostname = f"{label}.{ZONE}"
    _domains(bench, first, f"http://{hostname}/first")
    address = _address(bench, first)
    _added(bench, label, address)
    _recorded(bench, first, hostname)
    _domains(bench, second, f"http://{hostname}/second")
    _recorded(bench, second, hostname)
    bench.step = "Delete the first application"
    bench.api("DELETE", "applications/" + first)
    wait(lambda: bench.http.get("applications/" + first).status_code == 404, "the deleted application", 60)
    check(_values(label) == [address], "The record left while another application uses the hostname")
    bench.step = "Delete the second application"
    bench.api("DELETE", "applications/" + second)
    _removed(bench, label)


def test_PRDN_04(bench):
    """Run the record action twice and keep one record that Coolify still owns."""
    _start(bench)
    app = _app(bench)
    label = name()
    hostname = f"{label}.{ZONE}"
    _domains(bench, app, f"http://{hostname}")
    address = _address(bench, app)
    _added(bench, label, address)
    _recorded(bench, app, hostname)
    bench.step = "Ask for the same record again"
    record = bench.api("POST", f"applications/{app}/dns", 201, {"hostname": hostname})["record"]
    check(record["owned"] is True, "The second run lost the ownership of the record")
    check(_values(label) == [address], "The second run changed the record")
    _domains(bench, app, f"http://{name()}.{ZONE}")
    _removed(bench, label)


def test_PRDN_05(bench):
    """Offer a replacement when the user already has a CNAME record for the hostname."""
    _start(bench)
    app = _app(bench)
    label = name()
    hostname = f"{label}.{ZONE}"
    _control("/seed", zone=ZONE, name=label, type="CNAME", value="elsewhere.invalid.")
    _domains(bench, app, f"http://{hostname}")
    _address(bench, app)
    bench.step = "Wait for the automatic attempt to read the records"
    wait(lambda: f"{label} {ZONE}" in _state()["lookups"], "the record lookup", 60)
    bench.step = "Ask for the record"
    reply = bench.http.post(f"applications/{app}/dns", json={"hostname": hostname})
    check(_values(label, "CNAME") == ["elsewhere.invalid."] and not _values(label), "The record of the user changed")
    check(reply.status_code == 409, f"Expected a conflict with HTTP 409, got {reply.status_code}")


def test_PRDN_06(bench):
    """Add the record after the provider answers one request with a rate limit."""
    _start(bench)
    app = _app(bench)
    label = name()
    _control("/mode", limit=1)
    _domains(bench, app, f"http://{label}.{ZONE}")
    address = _address(bench, app)
    bench.step = "Wait for the limited request"
    wait(lambda: _state()["limited"] == 1, "one create request", 60)
    bench.step = "Wait for Coolify to try again"
    wait(lambda: _values(label) == [address], "the record after a passing rate limit", 90)


def test_PRDN_07(bench):
    """Remove the record of a removed domain also when the provider was slow to finish it."""
    _start(bench)
    app = _app(bench)
    label = name()
    _control("/mode", slow=40)
    _domains(bench, app, f"http://{label}.{ZONE}")
    address = _address(bench, app)
    _added(bench, label, address)
    bench.step = "Wait until the slow provider action is over"
    wait(lambda: _state()["slow_over"], "the end of the provider action", 90)
    _domains(bench, app, f"http://{name()}.{ZONE}")
    bench.step = "Wait for the old record to leave the provider"
    wait(lambda: not _values(label), "the removal of the record that Coolify created", 90)
