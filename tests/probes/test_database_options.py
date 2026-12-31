"""Check that database options work in the running database."""
import ipaddress
import subprocess
from urllib.parse import unquote

from ..bench import check, docker, wait
from .test_running_engines import PASSWORD, _command, _create, _encoded, _redis, _start, _ui_settings, _url

TABLES = {"redis": "redis", "keydb": "keydbs"}


def _ready(container, engine):
    wait(lambda: _redis(container, engine, "PING") == "PONG", "a PONG reply from the database", 90)


def _crash(container, engine):
    """Kill the server process without a shutdown save, then start the same container."""
    docker("kill", container)
    docker("start", container)
    _ready(container, engine)


def _durable(bench, engine):
    route, container = _create(bench, engine, **{engine + "_password": PASSWORD})
    started = _start(bench, route, container)
    _ready(container, engine)
    bench.step = "Check that the default settings keep a write after a crash"
    check(_redis(container, engine, "SET", "first", "kept") == "OK", "The first write failed")
    _crash(container, engine)
    check(_redis(container, engine, "GET", "first") == "kept", "The default settings lost a write in a crash")
    bench.step = "Add a custom configuration that sets only the eviction policy"
    bench.api("PATCH", route, 200, {engine + "_conf": _encoded("maxmemory-policy allkeys-lru\n")})
    _start(bench, route, container, started)
    _ready(container, engine)
    bench.step = "Check that a write still survives a crash"
    check(_redis(container, engine, "GET", "first") == "kept", "The custom configuration restart lost the data")
    check(_redis(container, engine, "SET", "second", "kept") == "OK", "The second write failed")
    _crash(container, engine)
    check(_redis(container, engine, "GET", "second") == "kept",
          "A write was lost in a crash after adding a custom configuration")


def _matches(container, path, host):
    """Say if the certificate in the container is valid for this host name or address."""
    certificate = docker("exec", container, "cat", path)
    try:
        ipaddress.ip_address(host)
        option = "-checkip"
    except ValueError:
        option = "-checkhost"
    result = subprocess.run(["openssl", "x509", "-noout", option, host], input=certificate,
                            capture_output=True, text=True, timeout=30)
    check(result.returncode in (0, 1) and "match" in result.stdout, "The certificate could not be read")
    return "does match" in result.stdout


def _tls_cycle(bench, engine):
    route, container = _create(bench, engine, **{engine + "_password": PASSWORD})
    bench.step = "Turn on TLS"
    _ui_settings(TABLES[engine], container, enable_ssl="TRUE")
    started = _start(bench, route, container)
    certificates = f"/etc/{engine}/certs"
    value, parsed = _url(bench, route, False, "rediss")
    check(parsed.hostname == container, "The TLS URL has an unexpected host name")
    bench.step = "Connect with the TLS URL and the Coolify CA"
    client = [engine + "-cli", "--no-auth-warning", "--tls", "--cacert", certificates + "/coolify-ca.crt",
              "-h", parsed.hostname, "-p", str(parsed.port), "-a", unquote(parsed.password or "")]
    wait(lambda: _command("exec", container, *client, "SET", "probe", "kept") == "OK",
         "a write over TLS", 90)
    check(_matches(container, certificates + "/server.crt", parsed.hostname),
          "The certificate does not match the host name of the URL")
    bench.step = "Turn off TLS"
    _ui_settings(TABLES[engine], container, enable_ssl="FALSE")
    _start(bench, route, container, started)
    value, parsed = _url(bench, route, False, "redis")
    check(parsed.port == 6379, "The URL without TLS has the wrong port")
    wait(lambda: _redis(container, engine, "GET", "probe") == "kept", "the data without TLS", 90)


def test_PRDS_01(bench):
    """Keep Redis writes after a crash when a custom configuration sets another option."""
    _durable(bench, "redis")


def test_PRDS_02(bench):
    """Keep KeyDB writes after a crash when a custom configuration sets another option."""
    _durable(bench, "keydb")


def test_PRDS_03(bench):
    """Reach a Dragonfly database with TLS on the port of its connection URL."""
    route, container = _create(bench, "dragonfly", dragonfly_password=PASSWORD)
    bench.step = "Turn on TLS"
    _ui_settings("dragonflies", container, enable_ssl="TRUE")
    _start(bench, route, container)
    _, parsed = _url(bench, route, False, "rediss")
    certificates = "/etc/dragonfly/certs/"

    def ping(port):
        return _command("exec", container, "redis-cli", "--no-auth-warning", "--tls", "--cacert",
                        certificates + "coolify-ca.crt", "--cert", certificates + "server.crt", "--key",
                        certificates + "server.key", "-h", container, "-p", str(port), "-a", PASSWORD, "PING")

    bench.step = "Wait for Dragonfly to answer over TLS on its default port or the URL port"
    wait(lambda: "PONG" in (ping(6379), ping(parsed.port)), "a TLS reply from Dragonfly", 90)
    bench.step = "Connect on the port of the connection URL"
    check(ping(parsed.port) == "PONG", "Dragonfly does not answer on the port of its TLS URL")


def test_PRDS_04(bench):
    """Issue a certificate that matches the public PostgreSQL URL in verify-full mode."""
    route, container = _create(bench, "postgresql")
    bench.step = "Turn on TLS in verify-full mode with a public port"
    _ui_settings("postgresqls", container, enable_ssl="TRUE", ssl_mode="'verify-full'")
    bench.api("PATCH", route, 200, {"is_public": True, "public_port": 18460})
    _start(bench, route, container)
    _, parsed = _url(bench, route, True, "postgresql")
    path = "/var/lib/postgresql/certs/server.crt"
    wait(lambda: _command("exec", container, "test", "-s", path) is not None, "the server certificate", 60)
    bench.step = "Compare the certificate with both URL host names"
    check(_matches(container, path, container), "The certificate does not match the internal host name")
    check(_matches(container, path, parsed.hostname), "The certificate does not match the public URL host")


def test_PRDS_05(bench):
    """Apply a changed public port timeout to the running public proxy."""
    route, container = _create(bench, "redis", redis_password=PASSWORD)
    _start(bench, route, container)
    bench.step = "Make the database public"
    bench.api("PATCH", route, 200, {"is_public": True, "public_port": 18461})

    def configured(seconds):
        text = _command("exec", container + "-proxy", "cat", "/etc/nginx/nginx.conf")
        return text is not None and f"proxy_timeout {seconds}s;" in text

    wait(lambda: configured(3600), "the public proxy with the default timeout", 90)
    bench.step = "Change the public port timeout"
    bench.api("PATCH", route, 200, {"public_port_timeout": 7})
    wait(lambda: configured(7), "the new timeout in the public proxy", 60)


def test_PRDS_06(bench):
    """Put the Redis password in the password part of the URL for a tag without a leading version."""
    route, container = _create(bench, "redis", redis_password=PASSWORD, image="redis:alpine3.21")
    _start(bench, route, container)
    _ready(container, "redis")
    bench.step = "Read the parts of the connection URL"
    _, parsed = _url(bench, route, False, "redis")
    check(unquote(parsed.password or "") == PASSWORD, "The Redis URL does not carry the password as a password")


def test_PRDS_07(bench):
    """Turn Redis TLS on and off without losing data."""
    _tls_cycle(bench, "redis")


def test_PRDS_08(bench):
    """Turn KeyDB TLS on and off without losing data."""
    _tls_cycle(bench, "keydb")
