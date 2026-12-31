import base64
import subprocess
import tempfile
from pathlib import Path

from ..bench import check, name, token


def _key_pair():
    """Make a throwaway SSH key. Fingerprints must be unique in a team."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)],
                       check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return path.read_text(), path.with_suffix(".pub").read_text()


def _gitlab_payload(**fields):
    # Coolify only saves this address. The GitLab API refuses private and documentation addresses.
    return {"name": name(), "html_url": "https://192.31.196.10", **fields}


def _github_payload(bench, **fields):
    bench.step = "Create a private key for the GitHub app"
    private, _ = _key_pair()
    key = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": private})
    return {
        "name": name(),
        "html_url": "https://10.20.30.40",
        "app_id": 101,
        "installation_id": 102,
        "client_id": "fixture-client",
        "client_secret": "fixture-client-secret",
        "webhook_secret": "fixture-webhook-secret",
        "private_key_uuid": key["uuid"],
        **fields,
    }


def _saved(bench, route, app_id):
    bench.step = "Read the app from the list"
    row = next((row for row in bench.api("GET", route) if row.get("id") == app_id), None)
    check(row is not None, "Expected the fixture app in the list")
    return row


def _server_route(bench, address):
    bench.step = "Find an existing SSH key for the fixture"
    keys = bench.api("GET", "security/keys")
    check(bool(keys), "Expected an existing SSH key")
    bench.step = "Create a server without SSH validation"
    server = bench.api("POST", "servers", 201, {
        "name": name(), "ip": f"192.0.2.{address}", "private_key_uuid": keys[0]["uuid"],
        "instant_validate": False,
    })
    return "servers/" + server["uuid"]


def _sentinel_edit(bench, route, field, value):
    bench.step = "Create a token with the deploy ability"
    bearer = token("deploy")
    bench.step = "Send the Sentinel setting"
    response = bench.http.request("PATCH", route + "/sentinel", json={field: value},
                                  headers={"Authorization": "Bearer " + bearer})
    check(response.status_code in (200, 422), f"Expected HTTP 200 or 422, got {response.status_code}")
    return response


def test_PCON_01(bench):
    """Create a GitLab app with a null SSH user and port."""
    payload = _gitlab_payload(custom_user=None, custom_port=None)
    bench.step = "Create a GitLab app with nullable SSH fields set to null"
    created = bench.api("POST", "gitlab-apps", 201, payload)
    saved = _saved(bench, "gitlab-apps", created["id"])
    check((saved.get("custom_user"), saved.get("custom_port")) == ("git", 22),
          "Expected the default custom_user and custom_port")


def test_PCON_02(bench):
    """Create a GitHub app with a null SSH user and port."""
    payload = _github_payload(bench, custom_user=None, custom_port=None)
    bench.step = "Create a GitHub app with nullable SSH fields set to null"
    created = bench.api("POST", "github-apps", 201, payload)
    saved = _saved(bench, "github-apps", created["id"])
    check((saved.get("custom_user"), saved.get("custom_port")) == ("git", 22),
          "Expected the default custom_user and custom_port")


def test_PCON_03(bench):
    """Handle a null SSH port in a GitLab app edit without a server error."""
    bench.step = "Create a GitLab app with a custom SSH port"
    app = bench.api("POST", "gitlab-apps", 201, _gitlab_payload(custom_port=2222))
    bench.step = "Send a null SSH port"
    response = bench.http.request("PATCH", f"gitlab-apps/{app['id']}", json={"custom_port": None})
    check(response.status_code in (200, 422), f"Expected HTTP 200 or 422, got {response.status_code}")
    check(_saved(bench, "gitlab-apps", app["id"]).get("custom_port") in (2222, 22),
          "Expected custom_port 2222 or 22 after a null port")


def test_PCON_04(bench):
    """Refuse a GitHub app name over 255 characters on edit, as create does."""
    payload = _github_payload(bench)
    bench.step = "Create a GitHub app"
    app = bench.api("POST", "github-apps", 201, payload)
    bench.step = "Send a name of 300 characters"
    response = bench.http.request("PATCH", f"github-apps/{app['id']}", json={"name": "n" * 300})
    check(response.status_code == 422, f"Expected HTTP 422, got {response.status_code}")
    check(_saved(bench, "github-apps", app["id"]).get("name") == payload["name"],
          "Expected the name to remain after the rejected edit")


def test_PCON_05(bench):
    """Keep a custom GitLab API URL when an edit repeats the same HTML URL."""
    payload = _gitlab_payload(api_url="https://192.31.196.11/custom/api/v4")
    bench.step = "Create a GitLab app with a custom API URL"
    app = bench.api("POST", "gitlab-apps", 201, payload)
    bench.step = "Send the unchanged HTML URL"
    bench.api("PATCH", f"gitlab-apps/{app['id']}", 200, {"html_url": payload["html_url"]})
    check(_saved(bench, "gitlab-apps", app["id"]).get("api_url") == payload["api_url"],
          "Expected the custom api_url to remain")


def test_PCON_06(bench):
    """Keep a custom GitHub API URL when an edit repeats the same HTML URL."""
    payload = _github_payload(bench, api_url="https://10.20.30.41/custom/api")
    bench.step = "Create a GitHub app with a custom API URL"
    app = bench.api("POST", "github-apps", 201, payload)
    bench.step = "Send the unchanged HTML URL"
    bench.api("PATCH", f"github-apps/{app['id']}", 200, {"html_url": payload["html_url"]})
    check(_saved(bench, "github-apps", app["id"]).get("api_url") == payload["api_url"],
          "Expected the custom api_url to remain")


def test_PCON_08(bench):
    """Accept a base64 private key on edit, as create does."""
    first, _ = _key_pair()
    second, public = _key_pair()
    bench.step = "Create a private key from base64 text"
    key = bench.api("POST", "security/keys", 201,
                    {"name": name(), "private_key": base64.b64encode(first.encode()).decode()})
    route = "security/keys/" + key["uuid"]
    bench.step = "Replace the private key with base64 text"
    bench.api("PATCH", route, 201, {"private_key": base64.b64encode(second.encode()).decode()})
    bench.step = "Read the replaced key"
    saved = bench.api("GET", route).get("public_key") or ""
    check(saved.split()[:2] == public.split()[:2], "Expected the public key of the new private key")


def test_PCON_11(bench):
    """Handle Sentinel history days above the 32-bit limit without a server error."""
    route = _server_route(bench, 202)
    response = _sentinel_edit(bench, route, "sentinel_metrics_history_days", 2147483648)
    if response.status_code == 200:
        bench.step = "Read the saved history days"
        check(bench.api("GET", route + "/sentinel").get("sentinel_metrics_history_days") == 2147483648,
              "Expected the saved sentinel_metrics_history_days")


def test_PCON_12(bench):
    """Handle a null SSH port in a GitHub app edit without a server error."""
    payload = _github_payload(bench, custom_port=2222)
    bench.step = "Create a GitHub app with a custom SSH port"
    app = bench.api("POST", "github-apps", 201, payload)
    bench.step = "Send a null SSH port"
    response = bench.http.request("PATCH", f"github-apps/{app['id']}", json={"custom_port": None})
    check(response.status_code in (200, 422), f"Expected HTTP 200 or 422, got {response.status_code}")
    check(_saved(bench, "github-apps", app["id"]).get("custom_port") in (2222, 22),
          "Expected custom_port 2222 or 22 after a null port")


def _telegram_thread(bench, value):
    """Save a thread ID, then restore the shared setting without hiding the first result."""
    route, field = "notifications/telegram", "telegram_notifications_server_patch_thread_id"
    bench.step = "Read the Telegram settings"
    original = bench.api("GET", route).get(field)
    bench.step = "Save the Telegram thread ID"
    saved = bench.http.request("PATCH", route, json={field: value}).status_code
    kept = saved == 200 and bench.api("GET", route).get(field) == value
    bench.step = "Restore the Telegram thread ID"
    restored = bench.http.request("PATCH", route, json={field: original}).status_code
    check(saved == 200, f"Saving the thread ID returned HTTP {saved}")
    check(kept, "The thread ID was not saved")
    check(restored == 200, f"Clearing the thread ID returned HTTP {restored}")


def test_PCON_09(bench):
    """Save a 200 character Telegram server patch thread ID."""
    _telegram_thread(bench, "7" * 200)


def test_PCON_10(bench):
    """Handle a long Sentinel custom URL without a server error."""
    route = _server_route(bench, 201)
    short = _sentinel_edit(bench, route, "sentinel_custom_url", "https://192.0.2.30/short")
    check(short.status_code == 200, f"A short Sentinel URL returned HTTP {short.status_code}")
    _sentinel_edit(bench, route, "sentinel_custom_url", "https://192.0.2.30/" + "a" * 300)


def test_PCON_13(bench):
    """Accept a GitLab instance on a private network, as the GitHub API and the dashboard do."""
    bench.step = "Create a GitLab app with a private network address"
    bench.api("POST", "gitlab-apps", 201, _gitlab_payload(html_url="https://10.20.30.50"))


def test_PCON_14(bench):
    """Save and clear a short Telegram server patch thread ID."""
    _telegram_thread(bench, "77")
