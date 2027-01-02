"""Check database maintenance commands with credentials from the local Vault fixture."""

import json
from pathlib import Path
from time import monotonic

from ..bench import CheckFailed, check, name, wait
from ..running import inspect
from .test_image_reports import run
from .test_running_backups import _executions, _schedule
from .test_running_engines import _command, _create, _ui_settings
from .test_secret_links import _link, provider


def _until(deadline, probe, label):
    try:
        return wait(probe, label, max(1, int(deadline - monotonic())))
    except CheckFailed as error:
        raise CheckFailed(f"Actual: {error}") from None


def _credential(bench, provider, route, field, password):
    _link(bench, provider, route, {"PROBE_PASSWORD": password})
    rows = bench.api("GET", route + "/envs")
    method = "PATCH" if any(row.get("key") == field for row in rows) else "POST"
    bench.api(method, route + "/envs", 201, {
        "key": field, "value": "{{vault.PROBE_PASSWORD}}", "is_runtime": True, "is_literal": True,
    })


def _has_password(container, field, password):
    info = inspect(container)
    return bool(info and field + "=" + password in info["Config"]["Env"])


def test_PRPH_14(bench, provider):
    """A MySQL backup should use the Vault root password that initialized the database."""
    deadline = monotonic() + 58
    stored, effective = name(), name()
    route, container = _create(bench, "mysql", mysql_root_password=stored, mysql_database="vault_probe")
    _credential(bench, provider, route, "MYSQL_ROOT_PASSWORD", effective)
    bench.step = "Start MySQL and authenticate over TCP with its resolved password"
    bench.api("POST", route + "/start", 200, {})
    query = ('MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysql --protocol=TCP -h 127.0.0.1 '
             '--connect-timeout=2 -u root -NBr "$MYSQL_DATABASE" -e "SELECT 1"')
    _until(deadline, lambda: _command("exec", container, "sh", "-ec", query) == "1", "an authenticated MySQL query")
    check(_has_password(container, "MYSQL_ROOT_PASSWORD", effective),
          "Actual: the running database did not get the Vault password")

    bench.step = "Verify a dump using the password of the running container"
    run("docker", "exec", container, "sh", "-ec",
        'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" mysqldump -u root "$MYSQL_DATABASE" > /dev/null',
        timeout=5, failure="Actual: mysqldump failed even with the running container's credentials")

    schedule = _schedule(bench, route, databases_to_backup="vault_probe")
    bench.step = "Check the Coolify backup of the same database"

    def finished():
        return next((row for row in _executions(bench, schedule) if row["status"] in ("success", "failed")), None)

    row = _until(deadline, finished, "a terminal MySQL backup execution")
    detail = json.dumps(row).lower()
    actual = "MySQL refused authentication" if "access denied" in detail or "1045" in detail else "the backup reported failure"
    check(row["status"] == "success", f"Expected a saved backup after mysqldump passed. Actual: {actual}.")
    check(row.get("size", 0) > 0, "Actual: Coolify reported success with an empty MySQL backup")


def test_PRPH_15(bench, provider):
    """Import a MongoDB archive when the Vault password contains a space."""
    deadline = monotonic() + 58
    password = name() + " " + name()
    route, container = _create(bench, "mongodb", mongo_initdb_database="vault_probe")
    _ui_settings("mongodbs", container, enable_ssl="FALSE")
    _credential(bench, provider, route, "MONGO_INITDB_ROOT_PASSWORD", password)
    bench.step = "Start MongoDB and check that its resolved credential works"
    bench.api("POST", route + "/start", 200, {})
    login = ('--host 127.0.0.1 --authenticationDatabase admin '
             '--username "$MONGO_INITDB_ROOT_USERNAME" --password "$MONGO_INITDB_ROOT_PASSWORD"')

    def mongo(expression):
        return _command("exec", container, "sh", "-ec",
                        f'mongosh --quiet {login} vault_probe --eval "$1"', "query", expression)

    _until(deadline, lambda: mongo("print(db.runCommand({ping:1}).ok)") == "1", "an authenticated MongoDB reply")
    check(_has_password(container, "MONGO_INITDB_ROOT_PASSWORD", password),
          "Actual: MongoDB did not get the Vault password with the space intact")
    check(mongo('db.probe.insertOne({_id:1, marker:"before"}); print("saved")') == "saved",
          "Actual: MongoDB did not save the original document")

    archive = "/tmp/" + name() + ".archive"
    try:
        bench.step = "Prove the archive can be dumped and restored with the resolved credential"
        remote = f"{container}:{archive}"
        run("docker", "exec", container, "sh", "-ec",
            f'mongodump {login} --db vault_probe --archive="$1"', "dump", archive,
            timeout=5, failure="Actual: mongodump could not create the control archive")
        run("docker", "exec", container, "sh", "-ec",
            f'mongorestore {login} --archive="$1" --nsFrom "vault_probe.*" --nsTo "vault_control.*"', "restore", archive,
            timeout=5, failure="Actual: the control restore could not read the archive with the resolved credential")
        run("docker", "cp", remote, archive, timeout=5, failure="Actual: the control archive could not be staged for import")
        Path(archive).chmod(0o644)

        bench.step = "Change the document and import the same archive through Coolify"
        check(mongo('db.probe.updateOne({_id:1}, {$set:{marker:"after"}}); print(db.probe.findOne({_id:1}).marker)') == "after",
              "Actual: MongoDB did not save the document change before import")
        activity = bench.api("POST", route + "/imports", 202, {
            "source": "server", "path": archive, "replace_existing": True,
        })["id"]

        def finished():
            row = bench.api("GET", f"{route}/imports/{activity}")
            return row if row["status"] not in ("queued", "pending", "running", "in_progress") else None

        result = _until(deadline, finished, "a terminal MongoDB import result")
        check(result["status"] == "finished" and result["exit_code"] == 0,
              "Actual: Coolify could not import an archive that mongorestore accepted with the same Vault credential")
        check(mongo('print(db.probe.findOne({_id:1})?.marker ?? "missing")') == "before",
              "Actual: the import reported success without restoring the original document")
    finally:
        Path(archive).unlink(missing_ok=True)
