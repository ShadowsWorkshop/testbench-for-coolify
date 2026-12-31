import base64
import secrets

from ..bench import check, name


def _payload(bench, **fields):
    project = bench.project()
    bench.step = "Find the localhost server"
    server = next(s["uuid"] for s in bench.api("GET", "servers") if s["name"] == "localhost")
    return dict(project_uuid=project, environment_name="production", server_uuid=server, name=name(),
                instant_deploy=False) | fields


def _database(bench, kind="postgresql", **fields):
    data = _payload(bench, **fields)
    bench.step = f"Create a stopped {kind} database"
    return "databases/" + bench.api("POST", "databases/" + kind, 201, data)["uuid"]


def _port():
    return 20000 + secrets.randbelow(40000)


def _encoded(text):
    return base64.b64encode(text.encode()).decode()


def _expect(row, **expected):
    for field, value in expected.items():
        check(field in row, f"Expected {field} in the response, field missing")
        check(row[field] == value, f"Unexpected saved value of {field}")


def _backup(bench, database, **fields):
    bench.step = "Create a backup schedule"
    data = dict(frequency="0 3 * * *") | fields
    return bench.api("POST", database + "/backups", 201, data)["uuid"]


def _saved_backup(bench, database, uuid):
    rows = [row for row in bench.api("GET", database + "/backups") if row["uuid"] == uuid]
    check(len(rows) == 1, "The backup schedule is missing from the list")
    return rows[0]


def _s3(bench, **fields):
    # A public IP address: saving a storage does not connect to it and needs no name lookup.
    data = dict(name=name(), endpoint="http://93.184.216.34:9000", bucket="bench-bucket", region="us-east-1",
                key="bench-access-key", secret="bench-secret-key") | fields
    bench.step = "Save an S3 storage without a connection test"
    return bench.api("POST", "s3-storages", 201, data)["uuid"]


def test_PDB_01(bench):
    """Reject moving a public database to a public port that another database uses."""
    used, own = _port(), _port()
    while own == used:
        own = _port()
    _database(bench, is_public=True, public_port=used)
    route = _database(bench, is_public=True, public_port=own)
    bench.step = "Change the second database to the port of the first database"
    bench.api("PATCH", route, 400, {"public_port": used})
    bench.step = "Check that the second database kept its port"
    _expect(bench.api("GET", route), public_port=own, is_public=True)


def test_PDB_02(bench):
    """Reject a public port that is not a number when creating a public database."""
    data = _payload(bench, is_public=True, public_port="not-a-port")
    bench.step = "Create a public database with a text value as public port"
    bench.api("POST", "databases/postgresql", 422, data)


def test_PDB_03(bench):
    """Reject public port zero when creating a database."""
    data = _payload(bench, public_port=0)
    bench.step = "Create a private database with public port zero"
    bench.api("POST", "databases/postgresql", 422, data)


def test_PDB_05(bench):
    """Reject an environment variable key sent as a list."""
    route = _database(bench)
    bench.step = "Send a list as the environment variable key"
    bench.api("POST", route + "/envs", 422, {"key": ["BENCH_KEY"], "value": "bench"})
    bench.step = "Check that no variable was saved"
    keys = [row["key"] for row in bench.api("GET", route + "/envs")]
    check("BENCH_KEY" not in keys and "Array" not in keys, "The rejected variable was saved")


def test_PDB_06(bench):
    """Keep an S3 storage name that is not empty after a null name edit."""
    route = "s3-storages/" + _s3(bench)
    bench.step = "Set the storage name to null"
    response = bench.http.request("PATCH", route, json={"name": None})
    check(response.status_code in (200, 422), f"Expected HTTP 200 or 422, got {response.status_code}")
    bench.step = "Check the storage name after the null edit"
    check(bool(bench.api("GET", route).get("name")), "The null edit removed the storage name")


def test_PDB_07(bench):
    """Accept numeric resource limits on database update as on create."""
    route = _database(bench, limits_cpus=1, limits_memory=0)
    _expect(bench.api("GET", route), limits_cpus="1", limits_memory="0")
    bench.step = "Update the limits with JSON numbers"
    bench.api("PATCH", route, 200, {"limits_cpus": 2, "limits_memory": 0})
    bench.step = "Check the updated limits"
    _expect(bench.api("GET", route), limits_cpus="2", limits_memory="0")


def test_PDB_08(bench):
    """Clear a custom PostgreSQL configuration with an empty value."""
    config = "max_connections = 111\n"
    route = _database(bench, postgres_conf=_encoded(config))
    saved = bench.api("GET", route)["postgres_conf"]
    check(saved.strip() == config.strip(), "The custom configuration was not saved")
    bench.step = "Clear the custom configuration"
    bench.api("PATCH", route, 200, {"postgres_conf": ""})
    bench.step = "Check that the custom configuration is empty"
    check(not bench.api("GET", route).get("postgres_conf"), "The custom configuration was not cleared")


def test_PDB_10(bench):
    """Keep other S3 destinations when an older client changes the primary storage."""
    database = _database(bench)
    first, second = _s3(bench), _s3(bench)
    backup = _backup(bench, database, save_s3=False, s3_storage_uuids=[first, second])
    _expect(_saved_backup(bench, database, backup), s3_storage_uuids=[first, second])
    bench.step = "Send only the second storage as the primary storage"
    bench.api("PATCH", f"{database}/backups/{backup}", 200, {"s3_storage_uuid": second})
    bench.step = "Check both storages and the new primary storage"
    _expect(_saved_backup(bench, database, backup), s3_storage_uuid=second,
            s3_storage_uuids=[second, first])


def test_PDB_11(bench):
    """Save zero as every retention value of a database backup."""
    database = _database(bench)
    fields = [f"database_backup_retention_{kind}_{place}"
              for kind in ("amount", "days", "max_storage") for place in ("locally", "s3")]
    backup = _backup(bench, database, **dict.fromkeys(fields, 5))
    _expect(_saved_backup(bench, database, backup), **dict.fromkeys(fields, 5))
    bench.step = "Set every retention value to zero"
    bench.api("PATCH", f"{database}/backups/{backup}", 200, dict.fromkeys(fields, 0))
    bench.step = "Check the zero values"
    _expect(_saved_backup(bench, database, backup), **dict.fromkeys(fields, 0))


def test_PDB_12(bench):
    """Keep a disabled backup schedule disabled after a frequency change."""
    database = _database(bench, "mysql", mysql_database="benchdata")
    kept = dict(enabled=False, database_backup_retention_amount_locally=0, timeout=120,
                missing_backup_notification_days=0, databases_to_backup="benchdata")
    backup = _backup(bench, database, **kept)
    _expect(_saved_backup(bench, database, backup), **kept)
    bench.step = "Change only the frequency"
    bench.api("PATCH", f"{database}/backups/{backup}", 200, {"frequency": "daily"})
    bench.step = "Check that the other settings did not change"
    _expect(_saved_backup(bench, database, backup), frequency="daily", **kept)


def test_PDB_13(bench):
    """Save a disabled volume backup schedule with zero retention."""
    database = _database(bench)
    bench.step = "Add a persistent storage"
    bench.api("POST", database + "/storages", 201,
              {"type": "persistent", "name": "bench-data", "mount_path": "/bench-data"})
    rows = bench.api("GET", database + "/storages")["persistent_storages"]
    storage = next(row["uuid"] for row in rows if row["mount_path"] == "/bench-data")
    zero = [f"retention_{kind}_{place}" for kind in ("amount", "days", "max_storage")
            for place in ("locally", "s3")]
    data = dict.fromkeys(zero, 0) | {"frequency": "daily", "enabled": False,
                                     "missing_backup_notification_days": 0}
    bench.step = "Set the volume backup schedule"
    saved = bench.api("PUT", f"{database}/storages/{storage}/backups", 201, data)
    _expect(saved, **data)


def test_PDB_14(bench):
    """Change a Redis password without losing the custom configuration."""
    config = "maxmemory-policy noeviction\n"
    route = _database(bench, "redis", redis_password="benchfirst1", redis_conf=_encoded(config))
    bench.step = "Change the Redis password"
    bench.api("PATCH", route, 200, {"redis_password": "benchsecond2"})
    bench.step = "Check the password variable and the configuration"
    values = [row["value"] for row in bench.api("GET", route + "/envs") if row["key"] == "REDIS_PASSWORD"]
    check(values == ["benchsecond2"], "The new Redis password was not saved")
    saved = bench.api("GET", route).get("redis_conf") or ""
    check(saved.strip() == config.strip(), "The custom configuration changed")


def test_PDB_15(bench):
    """Save a KeyDB password and custom configuration on create."""
    config = "maxmemory-policy noeviction\n"
    route = _database(bench, "keydb", keydb_password="benchkeydb1", keydb_conf=_encoded(config))
    row = bench.api("GET", route)
    _expect(row, keydb_password="benchkeydb1")
    check((row.get("keydb_conf") or "").strip() == config.strip(), "The custom configuration was not saved")


def test_PDB_16(bench):
    """Update the MongoDB initial database without changing the user name."""
    route = _database(bench, "mongodb", mongo_initdb_root_username="benchroot",
                      mongo_initdb_database="benchfirst")
    bench.step = "Change the initial database"
    bench.api("PATCH", route, 200, {"mongo_initdb_database": "benchsecond"})
    bench.step = "Check both MongoDB settings"
    _expect(bench.api("GET", route), mongo_initdb_database="benchsecond",
            mongo_initdb_root_username="benchroot")


def test_PDB_17(bench):
    """Keep S3 credentials and URL style after a description change."""
    route = "s3-storages/" + _s3(bench, use_path_style_endpoint=False, description="bench first")
    bench.step = "Clear the description"
    bench.api("PATCH", route, 200, {"description": None})
    bench.step = "Check the storage settings"
    _expect(bench.api("GET", route), description=None, use_path_style_endpoint=False,
            key="bench-access-key", secret="bench-secret-key", bucket="bench-bucket")
