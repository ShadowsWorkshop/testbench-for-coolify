from ..bench import check, name


def _server_payload(bench, address, **fields):
    bench.step = "Find an existing SSH key for the fixture"
    keys = bench.api("GET", "security/keys")
    check(bool(keys), "Expected an existing SSH key")
    return {
        "name": name(),
        "ip": f"192.0.2.{address}",
        "private_key_uuid": keys[0]["uuid"],
        "instant_validate": False,
        **fields,
    }


def _server(bench, address, **fields):
    payload = _server_payload(bench, address, **fields)
    bench.step = "Create a server without SSH validation"
    route = "servers/" + bench.api("POST", "servers", 201, payload)["uuid"]
    bench.step = "Read the new server"
    saved = bench.api("GET", route)
    check(saved.get("name") == payload["name"], "Expected the fixture server name")
    return route, saved


def test_PSRV_01(bench):
    """Reject a zero string as a server proxy type."""
    payload = _server_payload(bench, 101, proxy_type="0")
    bench.step = "Create a server with an invalid proxy type"
    bench.api("POST", "servers", 422, payload)
    bench.step = "Check that the rejected server was not created"
    check(all(row.get("name") != payload["name"] for row in bench.api("GET", "servers")),
          "Expected no server after the rejected create")


def test_PSRV_02(bench):
    """Keep a usable SSH port after a null port edit."""
    route, _ = _server(bench, 102, port=2222)
    bench.step = "Send a null SSH port"
    response = bench.http.request("PATCH", route, json={"port": None})
    check(response.status_code in (201, 422), f"Expected HTTP 201 or 422, got {response.status_code}")
    bench.step = "Read the SSH port after the null edit"
    # Keeping the port or going back to the default are both usable results.
    check(bench.api("GET", route).get("port") in (2222, 22), "Expected SSH port 2222 or 22 after a null port")


def test_PSRV_03(bench):
    """Handle a deployment timeout above the 32-bit limit without a server error."""
    route, saved = _server(bench, 103)
    bench.step = "Send a deployment timeout above the signed 32-bit limit"
    response = bench.http.request("PATCH", route, json={"dynamic_timeout": 2147483648})
    check(response.status_code in (201, 422), f"Expected HTTP 201 or 422, got {response.status_code}")
    bench.step = "Read the deployment timeout"
    expected = 2147483648 if response.status_code == 201 else saved["settings"].get("dynamic_timeout")
    check(bench.api("GET", route)["settings"].get("dynamic_timeout") == expected,
          "Expected the saved deployment timeout to match the response status")


def test_PSRV_04(bench):
    """Reject a port-only edit that would duplicate an SSH endpoint."""
    _server(bench, 104, port=2222)
    route, _ = _server(bench, 104, port=2223)
    bench.step = "Change only the port to an occupied SSH endpoint"
    bench.api("PATCH", route, 400, {"port": 2222})
    bench.step = "Read the SSH port after the duplicate check"
    check(bench.api("GET", route).get("port") == 2223, "Expected the original SSH port")


def test_PSRV_05(bench):
    """Turn off application image retention override with a partial cleanup edit."""
    route, _ = _server(bench, 105)
    route += "/docker-cleanup"
    bench.step = "Enable the retention override and set the cleanup threshold"
    bench.api("PATCH", route, 200, {
        "disable_application_image_retention": True,
        "docker_cleanup_threshold": 42,
    })
    bench.step = "Read the initial cleanup settings"
    saved = bench.api("GET", route)
    check(saved.get("disable_application_image_retention") is True, "Expected the retention override on")
    check(saved.get("docker_cleanup_threshold") == 42, "Expected cleanup threshold 42")
    bench.step = "Disable only the retention override"
    bench.api("PATCH", route, 200, {"disable_application_image_retention": False})
    bench.step = "Read the cleanup settings after the partial edit"
    saved = bench.api("GET", route)
    check(saved.get("disable_application_image_retention") is False, "Expected the retention override off")
    check(saved.get("docker_cleanup_threshold") == 42, "Expected the cleanup threshold to stay at 42")


def test_PSRV_06(bench):
    """Detect a duplicate destination before checking Docker over SSH."""
    route, _ = _server(bench, 106)
    route += "/destinations"
    bench.step = "Read the server's default destination"
    destinations = bench.api("GET", route)
    check(len(destinations) == 1, "Expected one default destination")
    destination = destinations[0]
    bench.step = "Create a destination for the default network again"
    bench.api("POST", route, 409, {"network": destination["network"], "name": name()})
    bench.step = "Read the destination list after the conflict"
    saved = bench.api("GET", route)
    check([row["uuid"] for row in saved] == [destination["uuid"]],
          "Expected only the original destination")


def _cloud_script(bench, script_name):
    bench.step = "Create a cloud-init template without running it"
    payload = {"name": script_name, "script": "#cloud-config\nruncmd: []"}
    route = "cloud-init-scripts/" + bench.api("POST", "cloud-init-scripts", 201, payload)["uuid"]
    bench.step = "Read the cloud-init template name"
    check(bench.api("GET", route).get("name") == script_name, "Expected the fixture template name")
    return route


def test_PSRV_07(bench):
    """Reject an array in a cloud-init script update."""
    script_name = name()
    route = _cloud_script(bench, script_name)
    bench.step = "Send a JSON array instead of script text"
    bench.api("PATCH", route, 422, {"name": name(), "script": ["fixture"]})
    bench.step = "Read the name after the rejected script edit"
    check(bench.api("GET", route).get("name") == script_name, "Expected the original template name")


def test_PSRV_08(bench):
    """Recreate a deleted cloud-init template under the same name."""
    script_name = name()
    route = _cloud_script(bench, script_name)
    bench.step = "Delete the fixture template"
    bench.api("DELETE", route)
    bench.step = "Read the deleted template by its old UUID"
    bench.api("GET", route, 404)
    replacement = _cloud_script(bench, script_name)
    check(replacement != route, "Expected a fresh UUID for the replacement template")


def _edit_or_reject(bench, route, data, ok=201):
    """Send an edit that the API may ignore or refuse, but must not fail on."""
    response = bench.http.request("PATCH", route, json=data)
    check(response.status_code in (ok, 422), f"Expected HTTP {ok} or 422, got {response.status_code}")
    return response.status_code


def test_PSRV_09(bench):
    """Keep a server SSH user after a null user edit."""
    route, saved = _server(bench, 109, user="deployer")
    check(saved.get("user") == "deployer", "Expected the SSH user deployer after the create")
    bench.step = "Send a null SSH user"
    _edit_or_reject(bench, route, {"user": None})
    bench.step = "Read the SSH user after the null edit"
    check(bench.api("GET", route).get("user") in ("deployer", "root"), "Expected a usable SSH user after a null user")


def test_PSRV_10(bench):
    """Keep a server address after a null IP edit."""
    route, _ = _server(bench, 110)
    bench.step = "Send a null IP address"
    _edit_or_reject(bench, route, {"ip": None})
    bench.step = "Read the IP address after the null edit"
    check(bench.api("GET", route).get("ip") == "192.0.2.110", "Expected the server IP address to remain")


def test_PSRV_11(bench):
    """Reject a list sent as the server IP address."""
    route, saved = _server(bench, 111)
    bench.step = "Send the IP address as a JSON list with a new name"
    bench.api("PATCH", route, 422, {"ip": ["192.0.2.111"], "name": name()})
    bench.step = "Read the server after the rejected edit"
    current = bench.api("GET", route)
    check((current.get("name"), current.get("ip")) == (saved.get("name"), "192.0.2.111"),
          "Expected the server name and IP address to remain unchanged")


def test_PSRV_12(bench):
    """Reject a list sent as the SMTP EHLO domain."""
    route = "notifications/email"
    bench.step = "Read the email notification settings"
    before = bench.api("GET", route).get("smtp_ehlo_domain")
    try:
        bench.step = "Send the SMTP EHLO domain as a JSON list"
        bench.api("PATCH", route, 422, {"smtp_ehlo_domain": ["mail.example.com"]})
        bench.step = "Read the SMTP EHLO domain after the rejected edit"
        check(bench.api("GET", route).get("smtp_ehlo_domain") == before, "Expected the SMTP EHLO domain unchanged")
    finally:
        if bench.api("GET", route).get("smtp_ehlo_domain") != before:
            bench.api("PATCH", route, 200, {"smtp_ehlo_domain": before})


def test_PSRV_13(bench):
    """Turn on image scanning for a new server when the team default is on."""
    bench.step = "Read the team image scanning default"
    before = bench.api("GET", "team")["scan_images_on_new_servers"]
    try:
        bench.step = "Turn on image scanning for new servers"
        bench.api("PATCH", "team", 200, {"scan_images_on_new_servers": True})
        check(bench.api("GET", "team").get("scan_images_on_new_servers") is True, "Expected the team default on")
        route, _ = _server(bench, 113)
        bench.step = "Read image scanning on the new server"
        check(bench.api("GET", route + "/image-scanning").get("is_image_scan_enabled") is True,
              "Expected image scanning on for the new server")
    finally:
        bench.api("PATCH", "team", 200, {"scan_images_on_new_servers": before})


def test_PSRV_14(bench):
    """Keep the server terminal enabled after a null terminal edit."""
    route, _ = _server(bench, 114)
    bench.step = "Enable the server terminal"
    bench.api("PATCH", route, 201, {"is_terminal_enabled": True})
    check(bench.api("GET", route)["settings"].get("is_terminal_enabled") is True, "Expected the terminal enabled")
    bench.step = "Send null for the terminal setting"
    _edit_or_reject(bench, route, {"is_terminal_enabled": None})
    bench.step = "Read the terminal setting after the null edit"
    check(bench.api("GET", route)["settings"].get("is_terminal_enabled") is True,
          "Expected the terminal to remain enabled")


def test_PSRV_15(bench):
    """Reject a duplicate server hostname that differs only in letter case."""
    host = name() + ".example.com"
    _server(bench, 115, ip=host)
    payload = _server_payload(bench, 115, ip=host.upper())
    bench.step = "Create a second server with the same hostname in capital letters"
    bench.api("POST", "servers", 400, payload)
    bench.step = "Check that the duplicate server was not created"
    check(all(row.get("name") != payload["name"] for row in bench.api("GET", "servers")),
          "Expected no duplicate server")


def _destination(bench, address):
    route, _ = _server(bench, address)
    bench.step = "Read the server's default destination"
    destinations = bench.api("GET", route + "/destinations")
    check(len(destinations) == 1, "Expected one default destination")
    return "destinations/" + destinations[0]["uuid"]


def test_PSRV_16(bench):
    """Keep a destination name when the new name is inside angle brackets."""
    route = _destination(bench, 116)
    bench.step = "Rename the destination to a name inside angle brackets"
    _edit_or_reject(bench, route, {"name": "<staging>"}, ok=200)
    bench.step = "Read the destination name"
    check(bool(bench.api("GET", route).get("name")), "Expected a destination name that is not empty")


def test_PSRV_17(bench):
    """Clear a server description with null."""
    route, saved = _server(bench, 117, description="Fixture description")
    check(saved.get("description") == "Fixture description", "Expected the description after the create")
    bench.step = "Clear the description"
    bench.api("PATCH", route, 201, {"description": None})
    bench.step = "Read the cleared description"
    check(bench.api("GET", route).get("description") in (None, ""), "Expected no description")


def test_PSRV_18(bench):
    """Remove a server wildcard domain with null."""
    route, _ = _server(bench, 118)
    bench.step = "Set a wildcard domain"
    bench.api("PATCH", route, 201, {"wildcard_domain": "https://apps.example.com"})
    check(bench.api("GET", route)["settings"].get("wildcard_domain") == "https://apps.example.com",
          "Expected the wildcard domain to be saved")
    bench.step = "Remove the wildcard domain"
    bench.api("PATCH", route, 201, {"wildcard_domain": None})
    bench.step = "Read the removed wildcard domain"
    check(bench.api("GET", route)["settings"].get("wildcard_domain") is None, "Expected no wildcard domain")


def _restore(bench, route, before, *fields):
    bench.api("PATCH", route, 200, {field: before.get(field) for field in fields})


def test_PSRV_19(bench):
    """Keep an SMTP timeout of zero."""
    route = "notifications/email"
    bench.step = "Read the email notification settings"
    before = bench.api("GET", route)
    try:
        bench.step = "Save an SMTP timeout of 0"
        response = bench.api("PATCH", route, 200, {"smtp_timeout": 0})
        check(response.get("smtp_timeout") == 0, "Expected SMTP timeout 0 in the update response")
        bench.step = "Read the SMTP timeout"
        check(bench.api("GET", route).get("smtp_timeout") == 0, "Expected SMTP timeout 0")
    finally:
        _restore(bench, route, before, "smtp_timeout")


def test_PSRV_20(bench):
    """Clear the SMTP EHLO domain with null."""
    route = "notifications/email"
    bench.step = "Read the email notification settings"
    before = bench.api("GET", route)
    try:
        bench.step = "Set an SMTP EHLO domain"
        bench.api("PATCH", route, 200, {"smtp_ehlo_domain": "mail.example.com"})
        check(bench.api("GET", route).get("smtp_ehlo_domain") == "mail.example.com", "Expected the EHLO domain")
        bench.step = "Clear the SMTP EHLO domain"
        bench.api("PATCH", route, 200, {"smtp_ehlo_domain": None})
        check(bench.api("GET", route).get("smtp_ehlo_domain") is None, "Expected no SMTP EHLO domain")
    finally:
        _restore(bench, route, before, "smtp_ehlo_domain")


def test_PSRV_21(bench):
    """Keep other Discord events after a partial notification edit."""
    route = "notifications/discord"
    first, second = "deployment_success_discord_notifications", "backup_failure_discord_notifications"
    bench.step = "Read the Discord notification settings"
    before = bench.api("GET", route)
    try:
        bench.step = "Turn on one event and turn off another"
        bench.api("PATCH", route, 200, {first: True, second: False})
        saved = bench.api("GET", route)
        check(saved.get(first) is True and saved.get(second) is False, "Expected both event choices to be saved")
        bench.step = "Edit only the first event"
        bench.api("PATCH", route, 200, {first: False})
        saved = bench.api("GET", route)
        check(saved.get(first) is False, "Expected the first event off")
        check(saved.get(second) is False, "Expected the second event to stay off")
    finally:
        _restore(bench, route, before, first, second)


def test_PSRV_22(bench):
    """Keep the other team setting after a partial team edit."""
    fallback, scan = "is_build_server_fallback_enabled", "scan_images_on_new_servers"
    bench.step = "Read the team settings"
    before = bench.api("GET", "team")
    try:
        bench.step = "Turn off the build server fallback"
        bench.api("PATCH", "team", 200, {fallback: False})
        check(bench.api("GET", "team").get(fallback) is False, "Expected the build server fallback off")
        bench.step = "Edit only the image scanning default"
        bench.api("PATCH", "team", 200, {scan: False})
        saved = bench.api("GET", "team")
        check(saved.get(scan) is False, "Expected the image scanning default off")
        check(saved.get(fallback) is False, "Expected the build server fallback to stay off")
    finally:
        _restore(bench, "team", before, fallback, scan)


def test_PSRV_23(bench):
    """Keep image scanner limits after editing one limit."""
    route, _ = _server(bench, 123)
    route += "/image-scanning"
    bench.step = "Set the Syft time limit and the CPU limit"
    bench.api("PATCH", route, 200, {"image_scan_syft_timeout": 300, "image_scan_cpus": 0.5})
    saved = bench.api("GET", route)
    check(saved.get("image_scan_syft_timeout") == 300 and saved.get("image_scan_cpus") == 0.5,
          "Expected the Syft time limit 300 and CPU limit 0.5")
    bench.step = "Edit only the Grype time limit"
    bench.api("PATCH", route, 200, {"image_scan_grype_timeout": 1200})
    bench.step = "Read all scanner limits"
    saved = bench.api("GET", route)
    check(saved.get("image_scan_grype_timeout") == 1200, "Expected the Grype time limit 1200")
    check(saved.get("image_scan_syft_timeout") == 300, "Expected the Syft time limit to stay at 300")
    check(saved.get("image_scan_cpus") == 0.5, "Expected the CPU limit to stay at 0.5")


def test_PSRV_24(bench):
    """Keep a named disk usage check frequency."""
    route, _ = _server(bench, 124)
    bench.step = "Save the disk usage check frequency daily"
    bench.api("PATCH", route, 201, {"server_disk_usage_check_frequency": "daily"})
    bench.step = "Read the disk usage check frequency"
    check(bench.api("GET", route)["settings"].get("server_disk_usage_check_frequency") == "daily",
          "Expected the disk usage check frequency daily")
