"""Git sources against a fake GitHub Enterprise API on the runner. No request reaches a real provider."""
import secrets
import subprocess

from ..bench import check, docker, name, wait
from ..running import IMAGE, host

FAKE = "testbench-gitsource"
NETWORK = "testbench-gitsource"
PORT = 8090
_SETUP = {}

SCRIPT = r'''
import json
import http.server as h
from urllib.parse import urlsplit, parse_qs

REPOS = [{"id": 1000 + i, "name": "repo-%03d" % i, "full_name": "bench/repo-%03d" % i,
          "owner": {"login": "bench"}, "private": True, "default_branch": "main"} for i in range(150)]
BRANCHES = [{"name": "branch-%02d" % i} for i in range(45)]

class Api(h.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, data, headers=()):
        raw = json.dumps(data).encode()
        self.send_response(status)
        for key, value in (("Content-Type", "application/json"), ("Content-Length", str(len(raw))), *headers):
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def page(self, rows, default):
        url = urlsplit(self.path)
        query = parse_qs(url.query)
        page = int(query.get("page", ["1"])[0])
        size = min(int(query.get("per_page", [str(default)])[0]), 100)
        links = []
        if page * size < len(rows):
            links.append(("Link", '<http://%s%s?per_page=%d&page=%d>; rel="next"'
                          % (self.headers["Host"], url.path, size, page + 1)))
        return rows[(page - 1) * size:page * size], links

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path == "/app/installations/1/access_tokens":
            self.send(201, {"token": "fixture-token", "expires_at": "2099-01-01T00:00:00Z"})
        else:
            self.send(401, {"message": "Bad credentials"})

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/installation/repositories":
            rows, links = self.page(REPOS, 30)
            self.send(200, {"total_count": len(REPOS), "repositories": rows}, links)
        elif path.endswith("/branches"):
            rows, links = self.page(BRANCHES, 30)
            self.send(200, rows, links)
        elif path.startswith("/repos/bench/"):
            repo = path.split("/")[3]
            self.send(200, {"id": 77, "name": repo, "full_name": "bench/" + repo, "private": True,
                            "owner": {"login": "bench"}, "default_branch": "main"})
        else:
            self.send(404, {"message": "Not Found"})

h.ThreadingHTTPServer(("", 8090), Api).serve_forever()
'''


def _answers():
    probe = f"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{PORT}/installation/repositories')"
    try:
        docker("exec", FAKE, "python", "-c", probe)
    except subprocess.CalledProcessError:
        return False
    return True


def _fake(bench):
    """Start the fake API on an internal network once and return its address."""
    if "url" not in _SETUP:
        host(bench)
        bench.step = "Start the fake Git API on an internal network"
        docker("network", "create", "--internal", NETWORK)
        docker("run", "-d", "--name", FAKE, "--network", NETWORK, IMAGE, "python", "-c", SCRIPT)
        docker("network", "connect", NETWORK, "coolify")
        wait(_answers, "the fake Git API", 60)
        address = docker("container", "inspect", "-f",
                         '{{(index .NetworkSettings.Networks "%s").IPAddress}}' % NETWORK, FAKE)
        check(address, "The fake Git API has no address")
        _SETUP["url"] = f"http://{address}:{PORT}"
    return _SETUP["url"]


def _source(bench, installation=1, **fields):
    url = _fake(bench)
    bench.step = "Create a throwaway private key"
    pem = subprocess.check_output(["openssl", "genrsa", "2048"], text=True, timeout=30, stderr=subprocess.DEVNULL)
    key = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": pem})["uuid"]
    data = dict(name=name(), html_url=url, api_url=url, app_id=secrets.randbelow(10**8) + 1,
                installation_id=installation, client_id="fixture-client", client_secret=secrets.token_hex(16),
                webhook_secret=secrets.token_hex(16), private_key_uuid=key) | fields
    bench.step = "Create a GitHub Enterprise source"
    return bench.api("POST", "github-apps", 201, data)


def _saved(bench, source):
    bench.step = "Read the saved source"
    return next(row for row in bench.api("GET", "github-apps") if row["id"] == source["id"])


def test_PRGS_01(bench):
    """List every branch of a repository that has more than one page."""
    source = _source(bench)
    bench.step = "List the branches"
    rows = bench.api("GET", f"github-apps/{source['id']}/repositories/bench/repo-000/branches")["branches"]
    check(len(rows) == 45, "The branch list is not complete")


def test_PRGS_02(bench):
    """List every repository of an installation that has more than one page."""
    source = _source(bench)
    bench.step = "List the repositories"
    rows = bench.api("GET", f"github-apps/{source['id']}/repositories")["repositories"]
    check(len({row["full_name"] for row in rows}) == 150, "The repository list is not complete")


def test_PRGS_03(bench):
    """Keep a custom API address when only the web address is sent in an edit."""
    url = _fake(bench)
    custom = url + "/api/v3"
    source = _source(bench, api_url=custom)
    check(_saved(bench, source).get("api_url") == custom, "Creation did not save the API address")
    bench.step = "Edit only the web address"
    bench.api("PATCH", f"github-apps/{source['id']}", 200, {"html_url": url})
    check(_saved(bench, source).get("api_url") == custom, "The custom API address was replaced")


def test_PRGS_04(bench):
    """Accept a GitLab source on a private network."""
    bench.step = "Create a GitLab source with a private network address"
    bench.api("POST", "gitlab-apps", 201, {"name": name(), "html_url": "http://10.255.255.1"})


def test_PRGS_05(bench):
    """Refuse a too long name in an edit of a GitHub source without a server error."""
    source = _source(bench)
    bench.step = "Save a name of 300 characters"
    response = bench.http.patch(f"github-apps/{source['id']}", json={"name": "a" * 300})
    check(response.status_code in (200, 422), f"Expected HTTP 200 or 422, got {response.status_code}")


def test_PRGS_06(bench):
    """Answer a null SSH port in an edit of a GitHub source without a server error."""
    source = _source(bench)
    bench.step = "Send null as the SSH port"
    response = bench.http.patch(f"github-apps/{source['id']}", json={"custom_port": None})
    check(response.status_code in (200, 422), f"Expected HTTP 200 or 422, got {response.status_code}")


def test_PRGS_07(bench):
    """Report a refused installation token without a server error."""
    source = _source(bench, installation=2)
    bench.step = "List repositories while the provider refuses the credentials"
    response = bench.http.get(f"github-apps/{source['id']}/repositories")
    check(400 <= response.status_code < 500, f"Expected a client error status, got {response.status_code}")


def test_PRGS_08(bench):
    """Create an application from a private repository and keep its source from deletion."""
    source = _source(bench)
    project = bench.project()
    bench.step = "Find the localhost server"
    server = next(s["uuid"] for s in bench.api("GET", "servers") if s["name"] == "localhost")
    bench.step = "Create a stopped application from a private repository"
    uuid = bench.api("POST", "applications/private-github-app", 201, {
        "project_uuid": project, "environment_name": "production", "server_uuid": server, "name": name(),
        "github_app_uuid": source["uuid"], "git_repository": "bench/my.site_v2", "git_branch": "main",
        "build_pack": "nixpacks", "ports_exposes": "3000", "autogenerate_domain": False})["uuid"]
    check(bench.api("GET", "applications/" + uuid).get("git_repository") == "bench/my.site_v2",
          "The repository name changed")
    bench.step = "Delete the source while the application uses it"
    bench.api("DELETE", f"github-apps/{source['id']}", 409)
