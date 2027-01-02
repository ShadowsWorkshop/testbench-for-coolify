"""Check the saved SSH connection when a manual tunnel is disabled twice."""

from ..bench import check, name
from .test_page_server_keys import _new_key


def test_PRPH_11(bench):
    """Keep the restored direct SSH address when a disable request is repeated."""
    direct = "192.0.2.181"
    tunnel_host = name() + ".invalid"
    bench.step = "Save an unvalidated fixture server with a direct SSH address"
    key = _new_key(bench)
    server = bench.api("POST", "servers", 201, {
        "name": name(), "ip": direct, "user": "fixture-operator", "port": 2222,
        "private_key_uuid": key, "proxy_type": "none", "instant_validate": False,
    })["uuid"]
    route = f"servers/{server}"
    tunnel = route + "/cloudflare-tunnel"

    def ssh_settings():
        row = bench.api("GET", route)
        return row.get("user"), row.get("port"), row.get("private_key_id")

    try:
        original = ssh_settings()
        bench.step = "Enable manual tunnel mode and save its SSH hostname"
        bench.api("POST", tunnel + "/enable", 200, {})
        bench.api("PATCH", route, 201, {"ip": tunnel_host})
        on = bench.api("GET", tunnel)
        check(on.get("is_cloudflare_tunnel") is True and on.get("ip") == tunnel_host and on.get("ip_previous") == direct,
              "Actual: the tunnel settings did not keep the direct address before disabling")

        bench.step = "Disable the tunnel once and check the direct address and SSH settings"
        bench.api("POST", tunnel + "/disable", 200, {})
        off = bench.api("GET", tunnel)
        check(off.get("is_cloudflare_tunnel") is False and off.get("ip") == direct and ssh_settings() == original,
              "Actual: the first disable did not restore the direct SSH connection settings")

        bench.step = "Repeat the same disable request and read the saved connection settings"
        bench.api("POST", tunnel + "/disable", 200, {})
        repeated = bench.api("GET", tunnel)
        check(repeated.get("is_cloudflare_tunnel") is False, "Actual: the repeated disable enabled tunnel mode")
        actual = "the server went back to the tunnel hostname" if repeated.get("ip") == tunnel_host else "the server saved a different SSH address"
        check(repeated.get("ip") == direct,
              f"Expected the already-disabled tunnel to keep the restored direct address. Actual: {actual}.")
        check(ssh_settings() == original, "Actual: the repeated disable changed the SSH user, port, or key")
    finally:
        bench.api("DELETE", route + "?remove_resources_from_server=false", 200)
        bench.api("DELETE", "security/keys/" + key, 200)
