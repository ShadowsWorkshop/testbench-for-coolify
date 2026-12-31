"""Hetzner Cloud integration against a fake API on the runner. No request reaches the real provider."""
import subprocess
import tempfile
from pathlib import Path

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..running import IMAGE, host
from ..workloads import restart_coolify

FAKE = "testbench-hetzner"
CONTROL = "http://127.0.0.1:18443"
_SETUP = {}

# The response forms follow the Http::fake calls for Hetzner in the Coolify tests.
SCRIPT = r'''
import base64, hashlib, json, re, ssl, threading, time
import http.server as h
from urllib.parse import urlsplit, parse_qs

lock = threading.Lock()
keys, servers, log, mode, count = [], {}, [], {}, [0]

def stock(i, n):
    return {"id": i, "name": n, "description": n, "cores": 2, "memory": 4.0, "disk": 40, "architecture": "x86",
            "locations": [{"id": 1, "name": "nbg1", "available": True, "deprecation": None}]}

LISTS = {
    "locations": [{"id": i, "name": n, "description": n, "country": "DE", "city": n}
                  for i, n in enumerate(["nbg1", "fsn1", "hel1", "ash", "hil"], 1)],
    "server_types": [stock(1, "cx22"), stock(2, "cx32"), stock(3, "cx42")],
    "images": [{"id": 100 + i, "name": "ubuntu-%d" % i, "type": "system", "deprecated": False,
                "architecture": "x86"} for i in (1, 2, 3)],
    "firewalls": [], "networks": [],
}

def fingerprint(public):
    digest = hashlib.md5(base64.b64decode(public.split()[1])).hexdigest()
    return ":".join(digest[i:i + 2] for i in range(0, 32, 2))

def add_key(title, public):
    count[0] += 1
    key = {"id": 5000 + count[0], "name": title, "public_key": public, "fingerprint": fingerprint(public)}
    keys.append(key)
    return key

class Base(h.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def body(self):
        size = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(size) or b"{}") or {}
        except ValueError:
            return {}

    def send(self, status, data, headers=()):
        raw = json.dumps(data).encode()
        self.send_response(status)
        for key, value in (("Content-Type", "application/json"), ("Content-Length", str(len(raw))), *headers):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def error(self, status, code, headers=()):
        self.send(status, {"error": {"code": code, "message": code}}, headers)

class Control(Base):
    def do_GET(self):
        with lock:
            self.send(200, {"keys": keys, "servers": list(servers.values()), "log": log})

    def do_POST(self):
        data = self.body()
        with lock:
            if self.path == "/reset":
                keys.clear(), servers.clear(), log.clear(), mode.clear()
            elif self.path == "/mode":
                mode.update(data)
            elif self.path == "/key":
                return self.send(200, add_key(data["name"], data["public_key"]))
        self.send(200, {})

class Api(Base):
    def handle_any(self):
        url = urlsplit(self.path)
        path, data = url.path, self.body()
        token = self.headers.get("Authorization", "")
        with lock:
            log.append({"method": self.command, "path": path, "body": data})
            kind = mode.get("kind") if mode.get("match") == self.command + " " + re.sub(r"/\d+", "/N", path) else None
        if kind == "429":
            return self.error(429, "rate_limit_exceeded",
                              (("Retry-After", "1"), ("RateLimit-Reset", str(int(time.time()) + 1))))
        if not token.startswith("Bearer fixture-good"):
            return self.error(401, "unauthorized")
        lock.acquire()
        try:
            status, reply = self.answer(path, url.query, data, kind)
        finally:
            lock.release()
        if kind == "timeout":
            time.sleep(40)
        if kind == "500":
            status, reply = 500, {"error": {"code": "server_error", "message": "server_error"}}
        try:
            self.send(status, reply)
        except OSError:
            pass

    def answer(self, path, query, data, kind):
        method = self.command
        one = re.fullmatch(r"/v1/servers/(\d+)", path)
        action = re.fullmatch(r"/v1/servers/(\d+)/actions/(\w+)", path)
        key = path[len("/v1/"):]
        if method == "GET" and (key in LISTS or key in ("servers", "ssh_keys")):
            rows = LISTS.get(key, keys if key == "ssh_keys" else list(servers.values()))
            page = int(parse_qs(query).get("page", ["1"])[0])
            more = page + 1 if page * 2 < len(rows) else None
            return 200, {key: rows[(page - 1) * 2:page * 2], "meta": {"pagination": {"next_page": more}}}
        if method == "POST" and path == "/v1/ssh_keys":
            if any(k["name"] == data["name"] or k["fingerprint"] == fingerprint(data["public_key"]) for k in keys):
                return 409, {"error": {"code": "uniqueness_error", "message": "uniqueness_error"}}
            return 201, {"ssh_key": add_key(data["name"], data["public_key"])}
        if method == "POST" and path == "/v1/servers":
            if any(s["name"] == data["name"] for s in servers.values()):
                return 409, {"error": {"code": "uniqueness_error", "message": "uniqueness_error"}}
            count[0] += 1
            row = {"id": 9000 + count[0], "name": data["name"], "status": "running",
                   "public_net": {"ipv4": {"ip": "203.0.113.%d" % (count[0] % 250 + 1)},
                                  "ipv6": {"ip": "2001:db8:%x::/64" % count[0]}}}
            servers[row["id"]] = row
            return 201, {"server": row, "action": {"id": 1, "status": "running"}}
        if one and int(one[1]) in servers:
            if method == "DELETE":
                del servers[int(one[1])]
                return 200, {"action": {"id": 2, "status": "success"}}
            return 200, {"server": servers[int(one[1])]}
        if action:
            return 201, {"action": {"id": 3, "status": "running"}}
        return 404, {"error": {"code": "not_found", "message": "not_found"}}

    do_GET = do_POST = do_DELETE = handle_any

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
    bench.step = "Create the test certificate authority"
    folder = _certificates()
    bench.step = "Start the fake provider API"
    docker("run", "-d", "--name", FAKE, "--restart", "unless-stopped", "--network", "coolify",
           "--network-alias", "api.hetzner.cloud", "-p", "127.0.0.1:18443:8081",
           "-v", f"{folder}:/fake:ro", IMAGE, "python", "-c", SCRIPT)
    wait(lambda: _answers(CONTROL), "the fake provider API", 60)
    bench.step = "Trust the test authority in Coolify and restart it"
    docker("exec", "-u", "root", "coolify", "sh", "-c",
           'printf "\\n%s\\n" "$1" >> /etc/ssl/certs/ca-certificates.crt', "sh", (folder / "ca.crt").read_text())
    restart_coolify()
    wait(lambda: _answers("http://127.0.0.1:8000/api/health"), "the Coolify health reply", 120)


def _control(path, **data):
    reply = httpx.post(CONTROL + path, json=data, timeout=10, trust_env=False)
    check(reply.status_code == 200, "The fake provider API refused a control request")
    return reply.json()


def _state():
    return httpx.get(CONTROL, timeout=10, trust_env=False).json()


def _sent(method, path):
    return [row["body"] for row in _state()["log"] if (row["method"], row["path"]) == (method, path)]


def _case(bench):
    """Set up once for each job, then clear the fake and save a fresh provider token."""
    if not _SETUP:
        _SETUP["ok"] = False
        _start(bench)
        _SETUP["ok"] = True
    check(_SETUP["ok"], "The fake provider setup failed in the first case")
    bench.step = "Check the address of the provider name"
    _resolves()
    _control("/reset")
    bench.step = "Save a provider token"
    return bench.api("POST", "cloud-tokens", 201,
                     {"provider": "hetzner", "token": "fixture-good-" + name(), "name": name()})["uuid"]


def _pem():
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)],
                       check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return path.read_text(), path.with_suffix(".pub").read_text().strip()


def _key(bench):
    private, public = _pem()
    bench.step = "Save a private key"
    title = name()
    uuid = bench.api("POST", "security/keys", 201, {"name": title, "private_key": private})["uuid"]
    return uuid, title, public


def _payload(token, key, **fields):
    return {"cloud_provider_token_uuid": token, "private_key_uuid": key, "location": "nbg1",
            "server_type": "cx22", "image": 101, "name": name(), "instant_validate": False, **fields}


def _create(bench, payload, step="Create a Hetzner server"):
    bench.step = step
    return bench.http.request("POST", "servers/hetzner", json=payload, timeout=120)


def _created(bench, payload, step="Create a Hetzner server"):
    response = _create(bench, payload, step)
    check(response.status_code == 201, f"Expected HTTP 201, got {response.status_code}")
    return response.json()


def _listed(bench, title):
    return any(row.get("name") == title for row in bench.api("GET", "servers"))


def _no_hidden_server(bench, title):
    bench.step = "Look for a provider server that Coolify does not list"
    left = any(row["name"] == title for row in _state()["servers"])
    check(not left or _listed(bench, title), "The provider keeps a server that Coolify does not list")


def test_PRCL_01(bench):
    """Save and validate a Hetzner token and refuse a wrong one."""
    token = _case(bench)
    bench.step = "Validate the saved token"
    check(bench.api("POST", f"cloud-tokens/{token}/validate", 200, {}).get("valid") is True,
          "Expected a valid token")
    title = name()
    bench.step = "Save a wrong token"
    bench.api("POST", "cloud-tokens", 400, {"provider": "hetzner", "token": "fixture-wrong", "name": title})
    check(all(row.get("name") != title for row in bench.api("GET", "cloud-tokens")),
          "Expected no saved row for the wrong token")


def test_PRCL_02(bench):
    """List every page of Hetzner locations, server types and images."""
    token = _case(bench)
    for route, total in (("locations", 5), ("server-types", 3), ("images", 3)):
        bench.step = f"List the {route}"
        rows = bench.api("GET", f"hetzner/{route}?cloud_provider_token_uuid={token}")
        check(len({row["id"] for row in rows}) == total, f"Expected all {total} rows of {route}")


def test_PRCL_03(bench):
    """Report the Hetzner rate limit as HTTP 429 when locations are listed."""
    token = _case(bench)
    _control("/mode", match="GET /v1/locations", kind="429")
    bench.step = "List locations during a rate limit"
    response = bench.http.get(f"hetzner/locations?cloud_provider_token_uuid={token}", timeout=90)
    check(response.status_code == 429, f"Expected HTTP 429, got {response.status_code}")


def test_PRCL_04(bench):
    """Do not call a good token invalid when Hetzner limits the request rate."""
    token = _case(bench)
    _control("/mode", match="GET /v1/servers", kind="429")
    bench.step = "Validate the token during a rate limit"
    response = bench.http.post(f"cloud-tokens/{token}/validate", json={}, timeout=60)
    check(response.status_code in (200, 429), f"Expected HTTP 200 or 429, got {response.status_code}")
    if response.status_code == 200:
        check("invalid" not in str(response.json().get("message")).lower(),
              "Coolify calls a good token invalid during a rate limit")


def test_PRCL_05(bench):
    """Create a Hetzner server with the chosen values and reuse an existing SSH key."""
    token = _case(bench)
    key, _, public = _key(bench)
    existing = _control("/key", name=name(), public_key=public)["id"]
    cloud_init = "#cloud-config\npackages:\n  - curl\n"
    payload = _payload(token, key, server_type="cx32", image=102, hetzner_ssh_key_ids=[777],
                       hetzner_firewall_ids=[11], hetzner_network_ids=[21], cloud_init_script=cloud_init)
    payload["name"] = "Web-01." + name()
    _created(bench, payload)
    bench.step = "Check the request to the provider"
    check(not _sent("POST", "/v1/ssh_keys"), "Coolify uploaded an SSH key that already exists")
    sent = _sent("POST", "/v1/servers")
    check(len(sent) == 1, "Expected one create request")
    expected = {"name": payload["name"].lower(), "server_type": "cx32", "image": 102, "location": "nbg1",
                "ssh_keys": [existing, 777], "firewalls": [{"firewall": 11}], "networks": [21]}
    wrong = [field for field, value in expected.items() if sent[0].get(field) != value]
    check(not wrong, f"The create request has other values for {', '.join(wrong)}")
    check(str(sent[0].get("user_data")).strip() == cloud_init.strip(), "The cloud-init script changed")


def test_PRCL_06(bench):
    """Send a numeric IPv6 switch to Hetzner as a boolean."""
    token = _case(bench)
    key, _, _ = _key(bench)
    _created(bench, _payload(token, key, enable_ipv6=0))
    bench.step = "Check the network switches in the create request"
    net = _sent("POST", "/v1/servers")[0]["public_net"]
    check(net.get("enable_ipv6") is False and net.get("enable_ipv4") is True,
          "The network switches were not sent as booleans")


def test_PRCL_07(bench):
    """Create a server after the private key was replaced in Coolify."""
    token = _case(bench)
    key, _, _ = _key(bench)
    _created(bench, _payload(token, key), "Create the first server")
    private, _ = _pem()
    bench.step = "Replace the private key"
    bench.api("PATCH", "security/keys/" + key, 201, {"private_key": private})
    response = _create(bench, _payload(token, key), "Create a server with the replaced key")
    check(response.status_code == 201, f"Expected HTTP 201, got {response.status_code}")


def test_PRCL_08(bench):
    """Leave no hidden server when Hetzner answers the create request too late."""
    token = _case(bench)
    key, _, _ = _key(bench)
    payload = _payload(token, key)
    _control("/mode", match="POST /v1/servers", kind="timeout")
    response = _create(bench, payload, "Create a server with a late provider answer")
    check(response.status_code >= 400 or _listed(bench, payload["name"]), "Success without a listed server")
    check(len(_sent("POST", "/v1/servers")) == 1, "Expected one create request")
    _no_hidden_server(bench, payload["name"])


def test_PRCL_09(bench):
    """Leave no hidden server when Hetzner creates it and then answers HTTP 500."""
    token = _case(bench)
    key, _, _ = _key(bench)
    payload = _payload(token, key)
    _control("/mode", match="POST /v1/servers", kind="500")
    response = _create(bench, payload, "Create a server with a failing provider answer")
    check(response.status_code >= 400 or _listed(bench, payload["name"]), "Success without a listed server")
    check(len(_sent("POST", "/v1/servers")) == 1, "Expected one create request")
    _no_hidden_server(bench, payload["name"])


def test_PRCL_10(bench):
    """Say that Hetzner backups could not be enabled for a new server."""
    token = _case(bench)
    key, _, _ = _key(bench)
    _control("/mode", match="POST /v1/servers/N/actions/enable_backup", kind="500")
    response = _create(bench, _payload(token, key, enable_backups=True), "Create a server with backups")
    bench.step = "Check the backup request and the reply"
    check(any(row["path"].endswith("/actions/enable_backup") for row in _state()["log"]),
          "Expected a backup request")
    check(response.status_code != 201 or "backup" in response.text.lower(),
          "Coolify reports success and does not mention the failed backups")


def test_PRCL_11(bench):
    """Delete a server with and without deletion at Hetzner."""
    token = _case(bench)
    key, _, _ = _key(bench)
    kept = _created(bench, _payload(token, key), "Create the server to keep at the provider")
    removed = _created(bench, _payload(token, key), "Create the server to delete at the provider")
    bench.step = "Delete from Coolify only"
    bench.api("DELETE", "servers/" + kept["uuid"])
    bench.step = "Delete from Coolify and the provider"
    bench.api("DELETE", f"servers/{removed['uuid']}?delete_from_provider=true")

    def ids():
        return {row["id"] for row in _state()["servers"]}

    wait(lambda: removed["hetzner_server_id"] not in ids(), "the deletion at the provider", 90)
    check(kept["hetzner_server_id"] in ids(), "A delete without the option removed the provider server")
