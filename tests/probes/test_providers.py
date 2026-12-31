"""DigitalOcean, Vultr and Hostinger against a fake API on the runner. No request reaches a real provider."""
import subprocess
import tempfile
from pathlib import Path

import httpx

from ..bench import CheckFailed, check, docker, name, wait
from ..running import IMAGE, host
from ..workloads import restart_coolify

FAKE = "testbench-providers"
CONTROL = "http://127.0.0.1:18453"
HOSTS = ("api.digitalocean.com", "api.vultr.com", "developers.hostinger.com")
_SETUP = {}

# The response forms follow the Coolify services and their Http::fake tests.
SCRIPT = r'''
import base64, hashlib, json, re, ssl, threading, time
import http.server as h
from urllib.parse import urlsplit, parse_qs

lock = threading.Lock()
keys, servers, log, mode, count = {"do": [], "vultr": []}, {}, [], {}, [0]
PROVIDERS = {"api.digitalocean.com": "do", "api.vultr.com": "vultr", "developers.hostinger.com": "hostinger"}
LISTS = {
    "do": {"regions": [{"slug": s, "name": s, "available": True} for s in ("nyc1", "ams3", "sfo3", "fra1", "sgp1")],
           "sizes": [{"slug": "s-%d" % i, "available": True} for i in (1, 2, 3)],
           "images": [{"id": 100 + i, "slug": "ubuntu-%d" % i, "public": True} for i in (1, 2, 3)]},
    "vultr": {"regions": [{"id": s, "city": s} for s in ("ewr", "ams", "lax", "fra", "sgp")],
              "plans": [{"id": "vc2-%d" % i} for i in (1, 2, 3)], "os": [{"id": i} for i in (1, 2, 3)]},
}

def fingerprint(public):
    digest = hashlib.md5(base64.b64decode(public.split()[1])).hexdigest()
    return ":".join(digest[i:i + 2] for i in range(0, 32, 2))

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

    def error(self, status, headers=()):
        self.send(status, {"id": "fixture_error", "error": "fixture error", "message": "fixture error"}, headers)

class Control(Base):
    def do_GET(self):
        with lock:
            self.send(200, {"servers": list(servers.values()), "log": log})

    def do_POST(self):
        data = self.body()
        with lock:
            if self.path == "/reset":
                keys["do"].clear(), keys["vultr"].clear(), servers.clear(), log.clear(), mode.clear()
            elif self.path == "/mode":
                mode.update(data)
            elif self.path == "/address":
                servers[str(data["id"])]["networks"]["v4"] = [{"type": "public", "ip_address": data["ip"]}]
        self.send(200, {})

class Api(Base):
    def handle_any(self):
        url = urlsplit(self.path)
        provider = PROVIDERS.get(self.headers.get("Host", "").split(":")[0])
        data = self.body()
        with lock:
            log.append({"provider": provider, "method": self.command, "path": url.path, "body": data})
            route = "%s %s %s" % (provider, self.command, re.sub(r"/\d+", "/N", url.path))
            kind = mode.get("kind") if mode.get("match") == route else None
        if kind == "429":
            return self.error(429, (("Retry-After", "1"), ("RateLimit-Reset", str(int(time.time()) + 1))))
        if not self.headers.get("Authorization", "").startswith("Bearer fixture-good"):
            return self.error(401)
        if kind == "404":
            return self.error(404)
        with lock:
            status, reply = self.answer(provider, url, data)
        # A 500 comes after the work is done, like a lost answer.
        if kind == "500":
            return self.error(500)
        self.send(status, reply)

    def answer(self, provider, url, data):
        method, path = self.command, url.path
        page = int((parse_qs(url.query).get("page") or parse_qs(url.query).get("cursor") or ["1"])[0])
        def paged(name, rows):
            more = page * 2 < len(rows)
            link = "https://fixture.invalid/v2/x?cursor=%d" % (page + 1)
            reply = {name: rows[(page - 1) * 2:page * 2]}
            if provider == "do":
                reply["links"] = {"pages": {"next": link}} if more else {}
            else:
                reply["meta"] = {"links": {"next": link if more else ""}}
            return 200, reply
        if method == "GET" and path == "/v2/account":
            return 200, {"account": {"status": "active"}}
        short = path.rsplit("/", 1)[-1]
        if provider in LISTS and method == "GET" and path == "/v2/" + short and short in LISTS[provider]:
            return paged(short, LISTS[provider][short])
        if path in ("/v2/account/keys", "/v2/ssh-keys"):
            if method == "GET":
                return paged("ssh_keys", keys[provider])
            count[0] += 1
            public = data.get("public_key") or data["ssh_key"]
            row = {"id": 5000 + count[0], "name": data["name"], "public_key": public, "ssh_key": public,
                   "fingerprint": fingerprint(public)}
            keys[provider].append(row)
            return 201, {"ssh_key": row}
        if method == "POST" and path == "/v2/droplets":
            count[0] += 1
            v4 = [] if mode.get("noip") else [{"type": "public", "ip_address": "203.0.113.%d" % count[0]}]
            row = {"id": 7000 + count[0], "name": data["name"], "status": "active", "networks": {"v4": v4, "v6": []}}
            servers[str(row["id"])] = row
            return 202, {"droplet": row}
        if method == "POST" and path == "/v2/instances":
            count[0] += 1
            row = {"id": "vultr-%d" % count[0], "label": data.get("label"), "status": "active",
                   "power_status": "running", "main_ip": "198.51.100.%d" % count[0], "v6_main_ip": ""}
            servers[row["id"]] = row
            return 202, {"instance": row}
        if path.startswith(("/v2/droplets/", "/v2/instances/")) and short in servers:
            if method == "DELETE":
                del servers[short]
                return 200, {}
            return 200, {"droplet" if "droplets" in path else "instance": servers[short]}
        if path == "/api/vps/v1/virtual-machines":
            if method == "GET":
                return 200, list(servers.values())
            count[0] += 1
            row = {"id": 8000 + count[0], "subscription_id": "sub-%d" % count[0], "state": "running",
                   "ipv4": [{"address": "192.0.2.%d" % count[0]}], "ipv6": []}
            servers[str(row["id"])] = row
            return 200, {"id": count[0], "virtual_machine": row}
        if path.startswith("/api/vps/v1/virtual-machines/") and short in servers:
            return 200, servers[short]
        if path.startswith("/api/vps/v1/public-keys/attach/") or path.endswith("/auto-renewal/disable"):
            return 200, {"message": "ok"}
        return 404, {"id": "not_found", "error": "not found", "message": "not found"}

    do_GET = do_POST = do_DELETE = handle_any

context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/fake/server.crt", "/fake/server.key")
api = h.ThreadingHTTPServer(("", 443), Api)
api.socket = context.wrap_socket(api.socket, server_side=True)
threading.Thread(target=api.serve_forever, daemon=True).start()
h.ThreadingHTTPServer(("", 8081), Control).serve_forever()
'''


def _run(folder, *args):
    subprocess.run(args, cwd=folder, check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _certificates():
    folder = Path(tempfile.mkdtemp())
    names = ",".join("DNS:" + item for item in HOSTS)
    (folder / "ext").write_text(f"subjectAltName={names}\nbasicConstraints=CA:FALSE\nextendedKeyUsage=serverAuth\n")
    _run(folder, "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.crt",
         "-days", "2", "-subj", "/CN=Testbench providers CA", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    _run(folder, "openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", "server.key", "-out", "server.csr",
         "-subj", "/CN=testbench-providers")
    _run(folder, "openssl", "x509", "-req", "-in", "server.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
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
    """Every provider name must lead to the fake, or no case may run."""
    try:
        address = docker("container", "inspect", "-f",
                         '{{(index .NetworkSettings.Networks "coolify").IPAddress}}', FAKE)
        found = [{row.split()[0] for row in docker("exec", "coolify", "getent", "hosts", item).splitlines()}
                 for item in HOSTS]
    except subprocess.CalledProcessError:
        raise CheckFailed("Could not prove that the provider names lead to the fake API") from None
    check(address and all(row == {address} for row in found), "A provider name does not lead to the fake API")


def _start(bench):
    host(bench)
    bench.step = "Create the test certificate authority"
    folder = _certificates()
    bench.step = "Start the fake provider API"
    aliases = [part for item in HOSTS for part in ("--network-alias", item)]
    docker("run", "-d", "--name", FAKE, "--restart", "unless-stopped", "--network", "coolify", *aliases,
           "-p", "127.0.0.1:18453:8081", "-v", f"{folder}:/fake:ro", IMAGE, "python", "-c", SCRIPT)
    wait(lambda: _answers(CONTROL), "the fake provider API", 60)
    bench.step = "Trust the test authority in Coolify and restart it"
    docker("exec", "-u", "root", "coolify", "sh", "-c",
           'printf "\\n%s\\n" "$1" >> /etc/ssl/certs/ca-certificates.crt', "sh", (folder / "ca.crt").read_text())
    restart_coolify()
    wait(lambda: _answers("http://127.0.0.1:8000/api/health"), "the Coolify health reply", 120)


def _control(path, **data):
    reply = httpx.post(CONTROL + path, json=data, timeout=10, trust_env=False)
    check(reply.status_code == 200, "The fake provider API refused a control request")


def _state():
    return httpx.get(CONTROL, timeout=10, trust_env=False).json()


def _sent(provider, method, path):
    return [row["body"] for row in _state()["log"]
            if (row["provider"], row["method"], row["path"]) == (provider, method, path)]


def _case(bench, provider):
    """Set up once for each job, clear the fake and save a fresh provider token."""
    if not _SETUP:
        _SETUP["ok"] = False
        _start(bench)
        _SETUP["ok"] = True
    check(_SETUP["ok"], "The fake provider setup failed in the first case")
    bench.step = "Check the address of the provider names"
    _resolves()
    _control("/reset")
    bench.step = "Save a provider token"
    return bench.api("POST", "cloud-tokens", 201,
                     {"provider": provider, "token": "fixture-good-" + name(), "name": name()})["uuid"]


def _key(bench):
    with tempfile.TemporaryDirectory() as folder:
        _run(folder, "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", "key")
        private = (Path(folder) / "key").read_text()
    bench.step = "Save a private key"
    return bench.api("POST", "security/keys", 201, {"name": name(), "private_key": private})["uuid"]


def _payload(bench, provider, token, **fields):
    chosen = {"digitalocean": {"region": "ams3", "size": "s-2", "image": 102},
              "vultr": {"region": "ams", "plan": "vc2-2", "os_id": 2},
              "hostinger": {"item_id": "hostingercom-vps-kvm2-usd-1m", "data_center_id": 19, "template_id": 1130}}
    return {"cloud_provider_token_uuid": token, "private_key_uuid": _key(bench), "name": name(),
            "instant_validate": False, **chosen[provider], **fields}


def _create(bench, provider, payload):
    bench.step = "Create a server at the provider"
    return bench.http.request("POST", "servers/" + provider, json=payload, timeout=120)


def _created(bench, provider, payload):
    response = _create(bench, provider, payload)
    check(response.status_code == 201, f"Expected HTTP 201, got {response.status_code}")
    return response.json()


def _listed(bench, uuid):
    return any(row.get("uuid") == uuid for row in bench.api("GET", "servers"))


def test_PRVP_01(bench):
    """Save and validate tokens of three providers and refuse wrong ones."""
    for provider in ("digitalocean", "vultr", "hostinger"):
        token = _case(bench, provider)
        bench.step = f"Validate the {provider} token"
        check(bench.api("POST", f"cloud-tokens/{token}/validate", 200, {}).get("valid") is True,
              f"Expected a valid {provider} token")
        bench.step = f"Save a wrong {provider} token"
        bench.api("POST", "cloud-tokens", 400, {"provider": provider, "token": "fixture-wrong", "name": name()})


def test_PRVP_02(bench):
    """List every page of DigitalOcean and Vultr choices."""
    for provider, routes in (("digitalocean", ("regions", "sizes", "images")), ("vultr", ("regions", "plans", "os"))):
        token = _case(bench, provider)
        for route in routes:
            bench.step = f"List the {provider} {route}"
            rows = bench.api("GET", f"{provider}/{route}?cloud_provider_token_uuid={token}")
            check(len(rows) == (5 if route == "regions" else 3), f"Expected every page of {provider} {route}")


def test_PRVP_03(bench):
    """Send one DigitalOcean create request when the answer is HTTP 500."""
    token = _case(bench, "digitalocean")
    payload = _payload(bench, "digitalocean", token)
    _control("/mode", match="do POST /v2/droplets", kind="500")
    response = _create(bench, "digitalocean", payload)
    check(response.status_code >= 400, "Expected an error reply")
    sent = len(_sent("do", "POST", "/v2/droplets"))
    check(sent == 1, f"Coolify sent the create request {sent} times")


def test_PRVP_04(bench):
    """Send one Vultr create request when the answer is HTTP 500."""
    token = _case(bench, "vultr")
    payload = _payload(bench, "vultr", token)
    _control("/mode", match="vultr POST /v2/instances", kind="500")
    response = _create(bench, "vultr", payload)
    check(response.status_code >= 400, "Expected an error reply")
    sent = len(_sent("vultr", "POST", "/v2/instances"))
    check(sent == 1, f"Coolify sent the create request {sent} times")


def test_PRVP_05(bench):
    """Send the chosen values and a numeric IPv6 switch to Vultr as a boolean."""
    token = _case(bench, "vultr")
    payload = _payload(bench, "vultr", token, enable_ipv6=0)
    _created(bench, "vultr", payload)
    bench.step = "Check the create request"
    sent = _sent("vultr", "POST", "/v2/instances")[0]
    expected = {"region": "ams", "plan": "vc2-2", "os_id": 2, "label": payload["name"]}
    wrong = [field for field, value in expected.items() if sent.get(field) != value]
    check(not wrong, f"The create request has other values for {', '.join(wrong)}")
    check(sent.get("enable_ipv6") is False, "The IPv6 switch was not sent as a boolean")


def test_PRVP_06(bench):
    """Report the DigitalOcean rate limit as HTTP 429 when regions are listed."""
    token = _case(bench, "digitalocean")
    _control("/mode", match="do GET /v2/regions", kind="429")
    bench.step = "List regions during a rate limit"
    response = bench.http.get(f"digitalocean/regions?cloud_provider_token_uuid={token}", timeout=90)
    check(response.status_code == 429, f"Expected HTTP 429, got {response.status_code}")


def test_PRVP_07(bench):
    """Do not call a good DigitalOcean token invalid when the provider fails."""
    token = _case(bench, "digitalocean")
    _control("/mode", match="do GET /v2/account", kind="500")
    bench.step = "Validate the token during a provider failure"
    response = bench.http.post(f"cloud-tokens/{token}/validate", json={}, timeout=60)
    check(response.status_code in (200, 500, 502), f"Expected HTTP 200, 500 or 502, got {response.status_code}")
    if response.status_code == 200:
        check("invalid" not in str(response.json().get("message")).lower(),
              "Coolify calls a good token invalid during a provider failure")


def test_PRVP_08(bench):
    """Free the Vultr token after deleting a server whose instance is already gone."""
    token = _case(bench, "vultr")
    created = _created(bench, "vultr", _payload(bench, "vultr", token))
    path = "/v2/instances/" + created["vultr_instance_id"]
    _control("/mode", match="vultr DELETE " + path, kind="404")
    bench.step = "Delete the server here and at the provider"
    bench.api("DELETE", f"servers/{created['uuid']}?delete_from_provider=true")
    wait(lambda: _sent("vultr", "DELETE", path), "the delete request at the provider", 90)

    def freed():
        return bench.http.delete("cloud-tokens/" + token).status_code == 200

    bench.step = "Delete the token of the deleted server"
    wait(freed, "a token that no server uses", 60)


def test_PRVP_09(bench):
    """Delete a Hostinger server at the provider through the API."""
    token = _case(bench, "hostinger")
    created = _created(bench, "hostinger", _payload(bench, "hostinger", token))
    bench.step = "Delete the server here and at Hostinger"
    response = bench.http.delete(f"servers/{created['uuid']}?delete_from_provider=true")
    check(response.status_code == 200, f"Expected HTTP 200, got {response.status_code}")
    wait(lambda: any(row["path"].endswith("/auto-renewal/disable") for row in _state()["log"]),
         "the end of the Hostinger renewal", 90)


def test_PRVP_10(bench):
    """Say that extra SSH keys could not be added to a new Hostinger server."""
    token = _case(bench, "hostinger")
    payload = _payload(bench, "hostinger", token, public_key_ids=[42])
    _control("/mode", match="hostinger POST /api/vps/v1/public-keys/attach/N", kind="500")
    response = _create(bench, "hostinger", payload)
    bench.step = "Check the key request and the reply"
    check(any("/public-keys/attach/" in row["path"] for row in _state()["log"]), "Expected a key request")
    check(response.status_code != 201 or "key" in response.text.lower(),
          "Coolify reports success and does not mention the missing SSH keys")


def test_PRVP_11(bench):
    """Fill in a late DigitalOcean address and keep the Droplet on a plain delete."""
    token = _case(bench, "digitalocean")
    payload = _payload(bench, "digitalocean", token, monitoring=False, enable_ipv6=False)
    _control("/mode", noip=True)
    # Instant validation reads the provider state every 30 seconds until the server has an address.
    created = _created(bench, "digitalocean", {**payload, "instant_validate": True})
    bench.step = "Check the create request"
    sent = _sent("do", "POST", "/v2/droplets")[0]
    expected = {"region": "ams3", "size": "s-2", "image": 102, "monitoring": False, "ipv6": False}
    wrong = [field for field, value in expected.items() if sent.get(field) != value]
    check(not wrong, f"The create request has other values for {', '.join(wrong)}")
    _control("/address", id=created["digitalocean_droplet_id"], ip="203.0.113.250")
    bench.step = "Wait for Coolify to save the late address"
    route = "servers/" + created["uuid"]
    wait(lambda: bench.api("GET", route).get("ip") == "203.0.113.250", "the late address", 120)
    bench.step = "Delete from Coolify only"
    bench.api("DELETE", route)
    check(any(row["id"] == created["digitalocean_droplet_id"] for row in _state()["servers"]),
          "A delete without the option removed the Droplet")
