"""Save and refuse values in more dashboard forms, then compare with the API."""
import re
import subprocess
import tempfile
from pathlib import Path

from ..bench import check, name, wait
from ..running import host
from .test_page_forms import edit, field, fixture, save, saved, shown, text, visit

REFUSAL = re.compile(r"must be|must not|may only|is required|field is invalid|format is invalid|Invalid", re.I)


def _refused(bench, page, path, route, label, value, keys, part=None):
    """Save an invalid value, expect an error at the form and no change in the API."""
    def read():
        row = bench.api("GET", route)
        row = row[part] if part else row
        return {key: text(row.get(key)) for key in keys}

    bench.step = "Read the values before the invalid input"
    before = read()
    visit(bench, page, path)
    bench.step = f"Enter an invalid value in the field {label}"
    box = field(page, label)
    box.fill(value)
    save(bench, page)
    bench.step = "Wait for an error at the form"
    # The browser can refuse the value before the server sees it.
    wait(lambda: page.get_by_text(REFUSAL).filter(visible=True).count() > 0
         or not box.evaluate("e => e.checkValidity()"), "an error for " + label, 30)
    visit(bench, page, path)  # Every request of the save has ended after the next page.
    changed = [key for key, old in read().items() if old != before[key]]
    check(not changed, "The invalid value changed: " + ", ".join(changed))


def test_PRPO_01(bench, page):
    """Save a server description with quotes and keep its connection fields."""
    path, route = fixture(bench)["server"]
    value = name() + ' "two words" it\'s'
    edit(bench, page, path, route, {"Description": value}, {"description": value}, ["name", "ip", "user", "port"])


def test_PRPO_02(bench, page):
    """Save the concurrent builds of a server and keep its other advanced settings."""
    path, route = fixture(bench)["server"]
    edit(bench, page, path + "/advanced", route, {"Concurrent builds": "3"}, {"concurrent_builds": "3"},
         ["dynamic_timeout", "deployment_queue_limit", "server_disk_usage_notification_threshold",
          "server_disk_usage_check_frequency"], "settings")


def test_PRPO_03(bench, page):
    """Refuse a server with zero concurrent builds."""
    path, route = fixture(bench)["server"]
    _refused(bench, page, path + "/advanced", route, "Concurrent builds", "0", ["concurrent_builds"], "settings")


def test_PRPO_04(bench, page):
    """Save the Docker cleanup threshold and keep the other cleanup settings."""
    path, route = fixture(bench)["server"]
    edit(bench, page, path + "/docker-cleanup", route, {"Disk threshold": "71"}, {"docker_cleanup_threshold": "71"},
         ["docker_cleanup_frequency", "force_docker_cleanup", "delete_unused_volumes", "delete_unused_networks"],
         "settings")


def test_PRPO_05(bench, page):
    """Refuse a Docker cleanup threshold above 99 percent."""
    path, route = fixture(bench)["server"]
    _refused(bench, page, path + "/docker-cleanup", route, "Disk threshold", "150",
             ["docker_cleanup_threshold"], "settings")


def test_PRPO_06(bench, page):
    """Save the description of a private key and keep the key."""
    host(bench)
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(path)], check=True)
        uuid = bench.api("POST", "security/keys", 201, {"name": name(), "private_key": path.read_text()})["uuid"]
    value = name()
    edit(bench, page, f"/security/private-key/{uuid}", f"security/keys/{uuid}", {"Description": value},
         {"description": value}, ["name", "fingerprint", "is_git_related"])


def test_PRPO_07(bench, page):
    """Save the Discord mention text and keep the channel switches."""
    host(bench)
    value = name()
    bench.step = "Turn on the Discord mention, which shows the text field"
    bench.api("PATCH", "notifications/discord", 200, {"discord_ping_enabled": True})
    edit(bench, page, "/notifications/discord", "notifications/discord", {"Mention text": value},
         {"discord_ping_text": value},
         ["discord_enabled", "discord_ping_enabled", "deployment_failure_discord_notifications",
          "deployment_success_discord_notifications"])


def test_PRPO_08(bench, page):
    """Keep an emptied healthcheck port empty."""
    path, route = fixture(bench)["application"]
    bench.step = "Set a healthcheck port"
    bench.api("PATCH", route, 200, {"health_check_port": "8081"})
    edit(bench, page, path + "/healthcheck", route, {"Port": ""}, {"health_check_port": ""},
         ["health_check_path", "health_check_host", "health_check_interval", "health_check_timeout"])


def test_PRPO_09(bench, page):
    """Refuse a healthcheck host with a space."""
    path, route = fixture(bench)["application"]
    _refused(bench, page, path + "/healthcheck", route, "Host", "two words", ["health_check_host"])


def test_PRPO_10(bench, page):
    """Refuse a CPU limit that is not a number."""
    path, route = fixture(bench)["application"]
    _refused(bench, page, path + "/resource-limits", route, "CPU limit", "plenty", ["limits_cpus"])


def test_PRPO_11(bench, page):
    """Rename a project and refuse a name with angle brackets."""
    path, route = fixture(bench)["project"]
    value = name()
    edit(bench, page, path, route, {"Name": value}, {"name": value}, ["description"])
    _refused(bench, page, path, route, "Name", "<prpo>", ["name", "description"])


def test_PRPO_12(bench, page):
    """Rename the team, keep its description and set the old name again."""
    host(bench)
    before = bench.api("GET", "teams/current")
    value = name()
    try:
        edit(bench, page, "/team", "teams/current", {"Name": value}, {"name": value}, ["description"])
    finally:
        visit(bench, page, "/team")
        bench.step = "Set the old team name again"
        field(page, "Name").fill(before["name"])
        if page.locator(".is-dirty").get_by_role("button", name="Save changes").count():
            save(bench, page)
            saved(bench, "teams/current", {"name": before["name"]}, before, ["description"])
