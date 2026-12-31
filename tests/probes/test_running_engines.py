"""Check database settings against the running engines and their native clients."""
import base64
import json
import os
import re
import subprocess
from urllib.parse import parse_qs, unquote, urlsplit

from ..bench import CheckFailed, check, docker, name, wait
from ..running import host, inspect, running, skipped_start

IMAGES = {
    "mysql": "mysql:8.4.7",
    "mariadb": "mariadb:11.4.8",
    "mongodb": "mongo:7.0.28",
    "keydb": "eqalpha/keydb:x86_64_v6.3.4",
    "redis": "redis:7.4.7-alpine",
    "dragonfly": "docker.dragonflydb.io/dragonflydb/dragonfly:v1.26.2",
    "clickhouse": "clickhouse/clickhouse-server:24.8.4.13",
    "postgresql": "postgres:15.15-alpine",
}
PASSWORD = "Probe%9@North:#A"


def _encoded(value):
    return base64.b64encode(value.encode()).decode()


def _create(bench, engine, **fields):
    server = host(bench)
    project = bench.project()
    bench.step = f"Create the stopped {engine} database"
    data = dict(project_uuid=project, environment_name="production", server_uuid=server,
                image=IMAGES[engine], name=name()) | fields
    uuid = bench.api("POST", "databases/" + engine, 201, data)["uuid"]
    return "databases/" + uuid, uuid


def _start(bench, route, container, previous=None):
    """Start the database. Pass the old Id to replace a running container first."""
    if previous:
        # A stop and a start, because Coolify can skip an accepted restart (PRDB-10).
        bench.step = "Stop the database before the next start"
        wait(lambda: bench.api("GET", route)["status"].startswith("running"), "a settled running database", 120)
        bench.api("POST", route + "/stop", 200, {})
        wait(lambda: inspect(container) is None and bench.api("GET", route)["status"].startswith("exited"),
             "a stopped database", 120)
    bench.step = "Request database start"
    bench.api("POST", route + "/start", 200, {})
    try:
        return running(bench, container, previous)["Id"]
    except CheckFailed:
        if not previous:
            raise
        check(not skipped_start(container), "Coolify accepted the start after a stop, but its record has a skipped start")
        raise CheckFailed("Coolify accepted the start after a stop, but no container runs") from None


def _command(*args):
    try:
        return docker(*args)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return None


def _mysql(container, engine, sql):
    prefix = engine.upper()
    return _command("exec", container, "sh", "-ec",
                    f'MYSQL_PWD="${prefix}_ROOT_PASSWORD" {engine} -h 127.0.0.1 -u root '
                    '--connect-timeout=3 -NBr -e "$1"', "query", sql)


def _mongo(container, query):
    return _command("exec", container, "sh", "-ec",
                    'mongosh --quiet --host 127.0.0.1 --authenticationDatabase admin '
                    '-u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --eval "$1"',
                    "query", query)


def _redis(container, engine, *args):
    return _command("exec", container, engine + "-cli", "--no-auth-warning", "-a", PASSWORD, "--raw", *args)


def _configured(bench, engine, field, fixtures, read, **fields):
    first, second, baseline = fixtures
    route, container = _create(bench, engine, **fields, **{field: _encoded(first[0])})
    started = _start(bench, route, container)
    bench.step = "Read the first setting from the running database"
    wait(lambda: read(container) == first[1], "the initial setting in a live reply", 60)
    for config, expected in (second, ("", baseline)):
        bench.step = "Change the custom configuration" if config else "Clear the custom configuration"
        bench.api("PATCH", route, 200, {field: _encoded(config)})
        started = _start(bench, route, container, started)
        bench.step = "Read the effective setting after restart"
        wait(lambda: read(container) == expected, "the changed or default setting in a live reply", 60)


def _sql_configs(bench, engine):
    one = "[mysqld]\n# Probe configuration: case, quotes, and punctuation\nmax_connections = \"137\"\n"
    two = "[mysqld]\n; New limit #2\nmax_connections = '173'\n"
    _configured(bench, engine, engine + "_conf", ((one, "137"), (two, "173"), "151"),
                lambda container: _mysql(container, engine, "SELECT @@GLOBAL.max_connections"))


def test_PREN_01(bench):
    """Replace and clear the quoted MySQL connection limit."""
    _sql_configs(bench, "mysql")


def test_PREN_02(bench):
    """Replace and clear the quoted MariaDB connection limit."""
    _sql_configs(bench, "mariadb")


def test_PREN_03(bench):
    """Replace and clear MongoDB profiling settings from custom YAML."""
    config = '# Profiling probe @North #1\nnet:\n  bindIpAll: true\noperationProfiling:\n  mode: "off"\n'
    first = config + "  slowOpThresholdMs: 137\n"
    second = config + "  slowOpThresholdMs: 173\n"
    _configured(bench, "mongodb", "mongo_conf", ((first, "137"), (second, "173"), "100"),
                lambda container: _mongo(container, "print(db.getProfilingStatus().slowms)"))


def _redis_configs(bench, engine):
    first = '# Probe policy @North #1\nmaxmemory-policy "allkeys-lru"\n'
    second = '# Probe policy @South #2\nmaxmemory-policy "volatile-ttl"\n'
    _configured(bench, engine, engine + "_conf",
                ((first, "maxmemory-policy\nallkeys-lru"), (second, "maxmemory-policy\nvolatile-ttl"),
                 "maxmemory-policy\nnoeviction"),
                lambda container: _redis(container, engine, "CONFIG", "GET", "maxmemory-policy"),
                **{engine + "_password": PASSWORD})


def test_PREN_04(bench):
    """Replace and clear the quoted KeyDB eviction policy."""
    _redis_configs(bench, "keydb")


def test_PREN_05(bench):
    """Replace and clear the quoted Redis eviction policy."""
    _redis_configs(bench, "redis")


def _url(bench, route, public, scheme):
    field = "external_db_url" if public else "internal_db_url"
    value = bench.api("GET", route).get(field)
    check(isinstance(value, str) and bool(value), "The API did not return the requested connection URL")
    try:
        parsed = urlsplit(value)
        schemes = ("postgres", "postgresql") if scheme == "postgresql" else (scheme,)
        check(parsed.scheme in schemes and bool(parsed.hostname) and bool(parsed.port),
              "The connection URL has the wrong scheme, host or port")
    except ValueError:
        check(False, "The API returned an invalid connection URL")
    return value, parsed


def _local(value, parsed):
    """Use the loopback address, because the public address of a CI runner accepts no connections."""
    host_part = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    value = value.replace(f"@{host_part}:", "@127.0.0.1:", 1)
    return value, urlsplit(value)


def _client(engine, container, value, parsed, public):
    image = IMAGES[engine]
    if engine in ("mysql", "mariadb"):
        options = parse_qs(parsed.query)
        ssl = ["--ssl-mode=" + options["ssl-mode"][0]] if "ssl-mode" in options else []
        args = [engine, "--protocol=TCP", "--connect-timeout=3", "-h", parsed.hostname, "-P", str(parsed.port),
                "-u", unquote(parsed.username or ""), "-p" + unquote(parsed.password or ""),
                *ssl, "-NBr", unquote(parsed.path.lstrip("/")), "-e", "SELECT 1"]
    elif engine == "mongodb":
        args = ["mongosh", "--quiet", "--eval",
                "print(db.getSiblingDB('admin').runCommand({listDatabases:1}).ok)", value]
    elif engine == "clickhouse":
        args = ["clickhouse-client", "--host", parsed.hostname, "--port", str(parsed.port),
                "--user", unquote(parsed.username or ""), "--password", unquote(parsed.password or ""),
                "--database", unquote(parsed.path.lstrip("/")), "--connect_timeout", "3", "--query", "SELECT 1"]
    else:
        image = IMAGES["redis"]
        args = ["redis-cli", "--no-auth-warning", "-u", value, "AUTH", unquote(parsed.password or "")]
    if engine == "dragonfly" and not public:
        return _command("run", "--rm", "--network", f"container:{container}", "--entrypoint", args[0], image,
                        *args[1:])
    if public:
        return _command("run", "--rm", "--network", "host", "--add-host", "host.docker.internal:host-gateway",
                        "--entrypoint", args[0], image, *args[1:])
    return _command("exec", container, *args)


def _public_urls(bench, engine, port, scheme, **fields):
    route, container = _create(bench, engine, is_public=True, public_port=port, **fields)
    _start(bench, route, container)
    expected = "OK" if engine == "dragonfly" else "1"
    for public in (False, True):
        bench.step = "Read and use the external connection URL" if public else "Read and use the internal connection URL"
        value, parsed = _url(bench, route, public, scheme)
        if public:
            value, parsed = _local(value, parsed)
        check(unquote(parsed.password or "") == PASSWORD, "The URL did not preserve the database password")
        check(not public or parsed.port == port, "The external URL points to the wrong public port")
        wait(lambda: _client(engine, container, value, parsed, public) == expected,
             "an authenticated reply through the advertised URL", 90)


def test_PREN_06(bench):
    """Connect to MySQL with both API URLs and a password with reserved URL characters."""
    _public_urls(bench, "mysql", 18550, "mysql", mysql_user="Sales_Owner",
                 mysql_password=PASSWORD, mysql_database="Sales_North")


def test_PREN_07(bench):
    """Connect to MariaDB through its internal and public URLs."""
    _public_urls(bench, "mariadb", 18551, "mysql", mariadb_user="Sales_Owner",
                 mariadb_password=PASSWORD, mariadb_database="Sales_North")


def test_PREN_08(bench):
    """Connect through MongoDB's advertised URLs when its custom config changes the listener."""
    route, container = _create(bench, "mongodb", is_public=True, public_port=18552,
                               mongo_initdb_root_username="Probe_Owner", mongo_initdb_root_password=PASSWORD,
                               mongo_initdb_database="Probe_Data",
                               mongo_conf=_encoded("net:\n  bindIpAll: true\n  port: 18556\n"))
    _start(bench, route, container)
    bench.step = "Confirm that the custom MongoDB listener accepts the saved administrator"
    query = "print(db.getSiblingDB('admin').runCommand({listDatabases:1}).ok)"
    wait(lambda: _command("exec", container, "sh", "-ec",
                          'mongosh --quiet --host 127.0.0.1 --port 18556 --authenticationDatabase admin '
                          '-u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --eval "$1"',
                          "query", query) == "1", "an authenticated reply on the configured MongoDB port", 60)
    bench.step = "Compare the advertised internal port with the working listener"
    value, parsed = _url(bench, route, False, "mongodb")
    check(parsed.port == 18556, "The internal URL does not point to the custom MongoDB port")
    wait(lambda: _client("mongodb", container, value, parsed, False) == "1",
         "an authenticated MongoDB reply through the internal URL", 60)
    bench.step = "Connect through the external MongoDB proxy"
    value, parsed = _local(*_url(bench, route, True, "mongodb"))
    check(parsed.port == 18552, "The external URL points to the wrong public port")
    wait(lambda: _client("mongodb", container, value, parsed, True) == "1",
         "an authenticated MongoDB reply through the external URL", 60)


def test_PREN_09(bench):
    """Use Dragonfly's API URLs to authenticate to its Redis protocol listener."""
    try:
        _public_urls(bench, "dragonfly", 18553, "redis", dragonfly_password=PASSWORD)
    except CheckFailed:
        if bench.step != "Wait for the running container":
            raise
        images = docker("image", "ls", "-q", IMAGES["dragonfly"])
        check(images, "The Dragonfly image was not pulled")
        rows = docker("ps", "-aq", "--filter", "ancestor=" + IMAGES["dragonfly"]).split()
        check(rows, "The image exists, but Coolify created no Dragonfly container")
        state = inspect(rows[0])["State"]
        raise CheckFailed(f"The Dragonfly container is {state['Status']} with exit code {state['ExitCode']}") from None


def test_PREN_10(bench):
    """Use ClickHouse's API URLs to make a native authenticated query."""
    _public_urls(bench, "clickhouse", 18554, "clickhouse",
                 clickhouse_admin_user="Probe_Owner", clickhouse_admin_password=PASSWORD)


def test_PREN_11(bench):
    """Carry a literal database environment value through start and restart."""
    route, container = _create(bench, "mariadb")
    envs = route + "/envs"
    first, second = "Spring $HOME #1: 'North'", 'Summer $HOME #2: "South"'
    env = dict(key="PROBE_LITERAL", value=first, is_literal=True)
    bench.step = "Save a literal value before starting MariaDB"
    bench.api("POST", envs, 201, env)
    started = _start(bench, route, container)
    bench.step = "Read the literal value from the running container"
    check(_command("exec", container, "printenv", env["key"]) == first,
          "The first literal value changed before reaching the container")
    bench.step = "Change the literal value through the environment API"
    bench.api("PATCH", envs, 201, env | {"value": second})
    _start(bench, route, container, started)
    bench.step = "Read the changed literal value after restart"
    check(_command("exec", container, "printenv", env["key"]) == second,
          "The changed literal value did not reach the container")


def _ui_settings(table, uuid, **fields):
    """Seed settings with no public write route on the disposable runner."""
    check(re.fullmatch(r"[A-Za-z0-9_-]+", uuid), "Invalid database fixture ID")
    values = ", ".join(f"{key} = {value}" for key, value in fields.items())
    sql = f"UPDATE standalone_{table} SET {values} WHERE uuid = '{uuid}' RETURNING uuid"
    if os.environ["DATABASE"] == "sqlite":
        script = ("import sqlite3,sys\n"
                  "with sqlite3.connect(sys.argv[1], timeout=10) as db:\n"
                  "    print(db.execute(sys.argv[2]).fetchone()[0])\n")
        try:
            result = subprocess.run(["sudo", "-n", "python3", "-c", script,
                                     "/data/coolify/sqlite/coolify.sqlite", sql], capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            check(False, "The runner could not seed the database settings")
        check(result.returncode == 0 and result.stdout.decode().strip() == uuid,
              "The SQLite fixture update failed")
    else:
        result = _command("exec", "coolify-db", "psql", "-XAtq", "-v", "ON_ERROR_STOP=1",
                          "-U", "coolify", "-d", "coolify", "-c", sql)
        check(result == uuid, "The PostgreSQL fixture update failed")


def _postgres(container, query, url=None):
    script = ('PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" '
              '-d "$POSTGRES_DB" -XAtq -v ON_ERROR_STOP=1 -c "$1"')
    if url:
        return _command("exec", container, "psql", url, "-XAtq", "-v", "ON_ERROR_STOP=1", "-c", query)
    return _command("exec", container, "sh", "-ec", script, "query", query)


def test_PREN_12(bench):
    """Apply PostgreSQL init arguments, host authentication, and an SQL init script on first start."""
    route, container = _create(bench, "postgresql", postgres_initdb_args="--locale=C --encoding=LATIN1",
                               postgres_host_auth_method="scram-sha-256")
    bench.step = "Seed the first-start SQL script"
    sql = "CREATE TABLE probe_init (marker integer); INSERT INTO probe_init VALUES (137);"
    scripts = json.dumps([dict(filename="01 Init.sql", content=sql)])
    _ui_settings("postgresqls", container, init_scripts=f"'{scripts}'")
    _start(bench, route, container)
    bench.step = "Read the initialized table, server encoding, and TCP authentication rule"
    wait(lambda: _postgres(container, "SELECT marker FROM probe_init") == "137",
         "the row from the SQL init script", 60)
    check(_postgres(container, "SHOW server_encoding") == "LATIN1", "The init encoding did not reach PostgreSQL")
    check(_command("exec", container, "printenv", "POSTGRES_HOST_AUTH_METHOD") == "scram-sha-256",
          "The host authentication setting did not reach the entrypoint")
    query = ("SELECT count(*) > 0 FROM pg_hba_file_rules "
             "WHERE type = 'host' AND auth_method = 'scram-sha-256' AND error IS NULL")
    check(_postgres(container, query) == "t", "PostgreSQL has no valid SCRAM host authentication rule")


def test_PREN_13(bench):
    """Use PostgreSQL's TLS URL and connect without TLS after disabling it."""
    route, container = _create(bench, "postgresql")
    bench.step = "Seed the required TLS mode"
    _ui_settings("postgresqls", container, enable_ssl="TRUE", ssl_mode="'require'")
    started = _start(bench, route, container)
    bench.step = "Connect with the returned PostgreSQL URL and inspect the session"
    value, parsed = _url(bench, route, False, "postgresql")
    check(parse_qs(parsed.query).get("sslmode") == ["require"], "The PostgreSQL URL did not require TLS")
    query = "SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()"
    wait(lambda: _postgres(container, query, value) == "t", "an encrypted PostgreSQL session", 60)
    bench.step = "Disable TLS"
    _ui_settings("postgresqls", container, enable_ssl="FALSE")
    _start(bench, route, container, started)
    bench.step = "Connect with the updated URL and inspect the session"
    value, parsed = _url(bench, route, False, "postgresql")
    check("sslmode" not in parse_qs(parsed.query), "The PostgreSQL URL still advertises a TLS mode")
    wait(lambda: _postgres(container, query, value) == "f", "an unencrypted PostgreSQL session", 60)


def _mysql_tls(container, parsed, mode):
    return _command("exec", container, "mysql", "--protocol=TCP", "--connect-timeout=3",
                    "-h", parsed.hostname, "-P", str(parsed.port), "-u", unquote(parsed.username or ""),
                    "-p" + unquote(parsed.password or ""), "--ssl-mode=" + mode,
                    "--get-server-public-key", "-NBr",
                    "-e", "SHOW SESSION STATUS LIKE 'Ssl_cipher'")


def test_PREN_14(bench):
    """Apply MySQL's required TLS mode and allow plaintext again after disabling it."""
    route, container = _create(bench, "mysql", mysql_user="Probe_Owner", mysql_password=PASSWORD)
    bench.step = "Seed the required MySQL TLS mode"
    _ui_settings("mysqls", container, enable_ssl="TRUE", ssl_mode="'REQUIRED'")
    started = _start(bench, route, container)
    bench.step = "Read the URL mode and check the cipher from the live session"
    _, parsed = _url(bench, route, False, "mysql")
    mode = parse_qs(parsed.query).get("ssl-mode")
    check(mode == ["REQUIRED"], "The MySQL URL did not require TLS")
    try:
        wait(lambda: (_mysql_tls(container, parsed, mode[0]) or "").startswith("Ssl_cipher\t"),
             "a MySQL session with a TLS cipher", 60)
    except CheckFailed:
        row = inspect(container)
        check(row and row["State"]["Running"] and not row["RestartCount"], "The MySQL container does not keep running")
        check(_mysql(container, "mysql", "SELECT 1") == "1", "The MySQL administrator cannot log in with TLS available")
        check(_mysql_tls(container, parsed, "PREFERRED") is not None, "The application user cannot log in")
        raise CheckFailed("MySQL accepts the login, but not with required TLS") from None
    bench.step = "Disable MySQL TLS enforcement"
    _ui_settings("mysqls", container, enable_ssl="FALSE")
    _start(bench, route, container, started)
    bench.step = "Read the updated URL and connect with TLS disabled in the client"
    _, parsed = _url(bench, route, False, "mysql")
    check("ssl-mode" not in parse_qs(parsed.query), "The MySQL URL still advertises a TLS mode")
    wait(lambda: _mysql_tls(container, parsed, "DISABLED") == "Ssl_cipher", "a plaintext MySQL session", 60)


def test_PREN_15(bench):
    """Apply MariaDB CPU, memory and swap limits with a host port and custom hostname."""
    route, container = _create(bench, "mariadb", limits_cpus="0.75", limits_cpu_shares=384,
                               limits_memory="512M", limits_memory_swap="768M")
    bench.step = "Seed the host port mapping and custom Docker hostname"
    _ui_settings("mariadbs", container, ports_mappings="'18555:3306'",
                 custom_docker_run_options="'--hostname=probe-db'")
    _start(bench, route, container)
    bench.step = "Read Docker's applied resource limits, port and hostname"
    row = inspect(container)
    check(row is not None, "The MariaDB container is missing")
    config = row["HostConfig"]
    check(config["NanoCpus"] == 750_000_000 or
          (config["CpuPeriod"] > 0 and config["CpuQuota"] * 4 == config["CpuPeriod"] * 3),
          "Docker did not apply the CPU limit")
    check(config["CpuShares"] == 384, "Docker did not apply the CPU shares")
    check(config["Memory"] == 512 * 1024 ** 2 and config["MemorySwap"] == 768 * 1024 ** 2,
          "Docker did not apply the memory and swap limits")
    check(any(binding["HostPort"] == "18555" for binding in config["PortBindings"].get("3306/tcp", [])),
          "Docker did not apply the MariaDB host port mapping")
    check(_command("exec", container, "hostname") == "probe-db", "Docker did not apply the custom hostname")


def test_PREN_16(bench):
    """Keep MySQL's connection URL usable after synchronizing a rotated user password."""
    route, container = _create(bench, "mysql", mysql_user="Probe_Owner", mysql_password=PASSWORD)
    started = _start(bench, route, container)
    bench.step = "Confirm the original application credentials work"
    value, parsed = _url(bench, route, False, "mysql")
    wait(lambda: _client("mysql", container, value, parsed, False) == "1", "a login with the original URL", 60)
    changed = "Rotated%2@South:#B"
    bench.step = "Rotate the login inside MySQL as required by the database settings"
    check(_mysql(container, "mysql", f"ALTER USER 'Probe_Owner'@'%' IDENTIFIED BY '{changed}'") == "",
          "MySQL did not change the application password")
    bench.step = "Verify that the old advertised credentials can no longer log in"
    check(_client("mysql", container, value, parsed, False) is None, "MySQL still accepts the old password")
    bench.step = "Synchronize the saved password through the API"
    bench.api("PATCH", route, 200, {"mysql_password": changed})
    _start(bench, route, container, started)
    bench.step = "Confirm the URL advertises a password that authenticates after restart"
    value, parsed = _url(bench, route, False, "mysql")
    check(unquote(parsed.password or "") == changed, "The connection URL still advertises stale credentials")
    wait(lambda: _client("mysql", container, value, parsed, False) == "1", "a login with the updated URL", 60)
