import base64
import json
import re

from ..bench import check, name, wait
from ..running import host

ENGINES = ("postgresql", "mysql", "mariadb", "mongodb", "redis", "keydb", "dragonfly", "clickhouse")
PRIVATE = ("password", "url", "secret", "token", "key")
RUNTIME = ("id", "uuid", "status", "config_hash", "server_status", "restart_count")
COMPOSE = """services:
  web:
    image: 'nginx:1.27-alpine'
"""


def _project(bench):
    """Create an empty project. Return it and its production environment."""
    project = bench.project()
    bench.step = "Find the environment"
    return project, bench.api("GET", f"projects/{project}/environments")[0]["uuid"]


def _link(bench, project, environment="production"):
    bench.step = "Link the environment to coolify.json"
    title = bench.api("GET", "projects/" + project)["name"]
    return bench.api("POST", "config/links", 201, {"project": title, "environment": environment, "mode": "api",
                                                  "server_uuid": bench.server})["uuid"]


def _document(resources):
    return {"version": 1, "resources": resources, "environments": {"production": {"branch": "main"}}}


def _status(bench, link, revision):
    def finished():
        rows = bench.api("GET", f"config/links/{link}/revisions")
        status = next(row["status"] for row in rows if row["uuid"] == revision)
        return None if status in ("planned", "applying") else status

    return wait(finished, "the end of the apply", 120)


def _send(bench, link, document):
    bench.step = "Apply the coolify.json file"
    response = bench.http.post(f"config/links/{link}/apply", json={"file": json.dumps(document)})
    check(response.status_code in (200, 202, 422), f"The apply returned HTTP {response.status_code}")
    return response.json()["uuid"]


def _approve(bench, revision):
    bench.step = "Approve the revision"
    bench.api("POST", f"config/revisions/{revision}/approve", 200, {})


def _apply(bench, link, document):
    """Apply a file, approve it if Coolify asks for that, and require success."""
    revision = _send(bench, link, document)
    status = _status(bench, link, revision)
    if status == "waiting_approval":
        _approve(bench, revision)
        status = wait(lambda: next((row["status"] for row in bench.api("GET", f"config/links/{link}/revisions")
                                    if row["uuid"] == revision and row["status"] in ("applied", "failed")), None),
                      "the approved apply", 120)
    check(status == "applied", f"The apply ended with status {status}")


def _export(bench, environment, count):
    bench.step = "Export the environment as coolify.json"
    document = bench.api("GET", f"environments/{environment}/config/export")
    check(len(document["resources"] or {}) == count, "The export does not hold the expected number of resources")
    return document


def _plan(bench, environment, document):
    bench.step = "Plan the coolify.json file"
    response = bench.http.post(f"environments/{environment}/config/plan", json={"file": json.dumps(document)})
    check(response.status_code in (200, 422), f"The plan returned HTTP {response.status_code}")
    return response.json()


def _changes(plan):
    return [change for change in plan["changes"] if change["kind"] != "import"]


def _unchanged(plan, after):
    check(not plan["errors"], f"The plan of {after} has errors")
    paths = sorted(f"{change['kind']} {change['path']}" for change in _changes(plan))
    check(not paths, f"The plan of {after} shows changes: {', '.join(paths[:5])}")


def _refused(bench, environment, valid, invalid, field, what):
    """The valid file plans without errors, the invalid one gets an error at the given field."""
    check(not _plan(bench, environment, valid)["errors"], "The plan of the valid control file has errors")
    errors = _plan(bench, environment, invalid)["errors"]
    check(any(field in error["path"] for error in errors), f"The plan accepts {what}")


def _copy(bench, document):
    """Apply an exported file to a new, empty project."""
    bench.step = "Create a second empty project"
    project = bench.project()
    document["environments"]["production"].pop("import", None)
    for entry in document["resources"].values():
        entry.pop("env", None)  # Values are never exported, so the copy goes without variables.
    _apply(bench, _link(bench, project), document)


def _twin(bench, kind, source):
    """Return the route of the copy, which has the same name as the source."""
    rows = [row for row in bench.api("GET", kind) if row["name"] == source["name"] and row["uuid"] != source["uuid"]]
    check(len(rows) == 1, "The second environment does not have one copy of the resource")
    return f"{kind}/{rows[0]['uuid']}"


def _database(**fields):
    return {"type": "postgresql", **fields}


def _web(domain):
    return {"type": "application", "build": {"pack": "dockerimage"},
            "image": {"name": "localhost:5000/testbench", "tag": "1"}, "ports": {"exposes": "8080"},
            "domains": [domain]}


def _named(bench, kind, title):
    rows = [row for row in bench.api("GET", kind) if row["name"] == title]
    check(len(rows) == 1, "The apply did not create the one resource of the file")
    return f"{kind}/{rows[0]['uuid']}"


def _applied(bench, resources):
    """Apply resources to a new project. Return its environment and link."""
    host(bench)
    project, environment = _project(bench)
    link = _link(bench, project)
    _apply(bench, link, _document(resources))
    return environment, link


def test_PRCG_01(bench):
    """Copy one database of each engine to a second environment with equal settings."""
    host(bench)
    project, environment = _project(bench)
    sources = {}
    for engine in ENGINES:
        bench.step = f"Create the {engine} database"
        uuid = bench.api("POST", "databases/" + engine, 201,
                         {"project_uuid": project, "environment_name": "production",
                          "server_uuid": bench.server, "name": name()})["uuid"]
        sources[engine] = bench.api("GET", "databases/" + uuid)
    document = _export(bench, environment, len(ENGINES))
    _unchanged(_plan(bench, environment, document), "the own export")
    _copy(bench, document)
    different = []
    for engine, source in sources.items():
        bench.step = f"Compare the {engine} copy"
        copy = bench.api("GET", _twin(bench, "databases", source))
        for field, value in source.items():
            if (field in RUNTIME or field.endswith(("_id", "_at", "_uuid")) or field.startswith("last_")
                    or any(word in field for word in PRIVATE) or isinstance(value, (dict, list))):
                continue
            if copy.get(field) != value:
                different.append(f"{engine}.{field}")
    check(not different, f"Settings differ in the copy: {', '.join(different[:8])}")


def test_PRCG_02(bench):
    """Keep an edited Compose file of a template service in the copy of its exported file."""
    host(bench)
    project, environment = _project(bench)
    bench.step = "Create a service from a template"
    uuid = bench.api("POST", "services", 201, {"project_uuid": project, "environment_name": "production",
                                              "server_uuid": bench.server, "type": "uptime-kuma",
                                              "name": name()})["uuid"]
    compose = bench.api("GET", "services/" + uuid)["docker_compose_raw"]
    edited, count = re.subn(r"(?m)^( +)image:.*$", r"\g<0>\n\1labels:\n\1  - bench.edited=true", compose, count=1)
    check(count == 1, "The template has no image line to edit")
    bench.step = "Change the Compose file of the service"
    bench.api("PATCH", "services/" + uuid, 200, {"docker_compose_raw": base64.b64encode(edited.encode()).decode()})
    source = bench.api("GET", "services/" + uuid)
    check("bench.edited" in source["docker_compose_raw"], "Coolify did not store the edited Compose file")
    document = _export(bench, environment, 1)
    _copy(bench, document)
    bench.step = "Read the Compose file of the copy"
    copy = bench.api("GET", _twin(bench, "services", source))
    check("bench.edited" in copy["docker_compose_raw"], "The copy lost the edit of the template Compose file")


def test_PRCG_03(bench):
    """Remove a service domain from coolify.json and no longer serve it after the apply."""
    title, domain = name(), f"http://{name()}.example.test"
    entry = {"type": "service", "compose": COMPOSE, "services": {"web": {"domains": [domain]}}}
    environment, link = _applied(bench, {title: entry})
    route = _named(bench, "services", title)

    def domains():
        return [part for app in bench.api("GET", route)["applications"] for part in (app["fqdn"] or "").split(",")]

    check(domain in domains(), "The first apply did not set the domain")
    removed = _document({title: {"type": "service", "compose": COMPOSE}})
    plan = _plan(bench, environment, removed)
    check(any(change["path"].startswith("services") for change in _changes(plan)),
          "The plan does not list the removed domain")
    _apply(bench, link, removed)
    bench.step = "Read the domains of the service"
    check(domain not in domains(), "The service keeps a domain that the applied plan removed")


def test_PRCG_04(bench):
    """Plan the removal of every volume backup schedule as a destructive change."""
    title = name()
    database = _database(storage_backups={"postgres-data": {"frequency": "daily"}})
    environment, _ = _applied(bench, {title: database})
    _unchanged(_plan(bench, environment, _document({title: database})), "the applied file")
    plan = _plan(bench, environment, _document({title: _database(storage_backups={})}))
    changes = [change for change in _changes(plan) if change["path"].startswith("storage_backups")]
    check(changes, "The plan does not list the removed schedule")
    check(all(change["destructive"] for change in changes),
          "The removal of all volume backup schedules needs no approval")


def test_PRCG_05(bench):
    """Refuse a database backup with an invalid frequency at plan time."""
    host(bench)
    project, environment = _project(bench)
    _link(bench, project)
    title = name()
    valid, invalid = (_document({title: _database(backups=[{"frequency": text, "save_s3": False}])})
                      for text in ("daily", "not a schedule"))
    _refused(bench, environment, valid, invalid, "backups", "an invalid backup frequency")


def test_PRCG_06(bench):
    """Refuse two public databases with the same public port at plan time."""
    host(bench)
    project, environment = _project(bench)
    _link(bench, project)
    first, second = name(), name()

    def document(port):
        return _document({first: _database(public={"enabled": True, "port": 18311}),
                          second: _database(public={"enabled": True, "port": port})})

    _refused(bench, environment, document(18312), document(18311), "public", "one public port for two databases")


def test_PRCG_07(bench):
    """Leave S3 off for a database backup that names no S3 storage."""
    title = name()
    _applied(bench, {title: _database(backups=[{"frequency": "daily"}])})
    bench.step = "Read the backup schedule"
    rows = bench.api("GET", _named(bench, "databases", title) + "/backups")
    check(len(rows) == 1, "The apply did not create one backup schedule")
    check(not rows[0]["save_s3"], "The schedule without an S3 storage has S3 upload turned on")


def test_PRCG_08(bench):
    """Keep the remaining database backup schedule when the first one is removed from the file."""
    title = name()
    daily, weekly = ({"frequency": text, "save_s3": False} for text in ("daily", "weekly"))
    _, link = _applied(bench, {title: _database(backups=[daily, weekly])})
    route = _named(bench, "databases", title) + "/backups"

    def schedules():
        bench.step = "Read the backup schedules"
        return {row["frequency"]: row["uuid"] for row in bench.api("GET", route)}

    before = schedules()
    check(set(before) == {"daily", "weekly"}, "The apply did not create both schedules")
    _apply(bench, link, _document({title: _database(backups=[weekly])}))
    after = schedules()
    check(set(after) == {"weekly"}, "The apply did not leave only the weekly schedule")
    check(after["weekly"] == before["weekly"], "The weekly schedule took over the record of the removed one")


def test_PRCG_09(bench):
    """Refuse two applications with the same domain in one coolify.json file."""
    host(bench)
    project, environment = _project(bench)
    _link(bench, project)
    first, second = name(), name()
    domain, other = (f"http://{name()}.example.test" for _ in range(2))
    valid, invalid = (_document({first: _web(domain), second: _web(value)}) for value in (other, domain))
    _refused(bench, environment, valid, invalid, "domains", "one domain for two applications")


def test_PRCG_10(bench):
    """Fail an apply with a too long description completely and report a clear status."""
    host(bench)
    project, environment = _project(bench)
    link = _link(bench, project)
    document = _document({name(): _database(), name(): _database(description="x" * 300)})
    revision = _send(bench, link, document)
    status = _status(bench, link, revision)
    check(status == "failed", f"The apply with a too long description ended with status {status}")
    rows = bench.api("GET", f"config/links/{link}/revisions")
    check(next(row for row in rows if row["uuid"] == revision)["error"], "The failed revision has no error text")
    _export(bench, environment, 0)


def test_PRCG_11(bench):
    """Suspend, resume, apply twice, approve a removal and retry a failed revision."""
    kept, extra = name(), name()
    both = {kept: _database(), extra: _database()}
    environment, link = _applied(bench, both)
    bench.step = "Suspend the link"
    bench.api("POST", f"config/links/{link}/suspend", 200, {})
    response = bench.http.post(f"config/links/{link}/apply", json={"file": json.dumps(_document(both))})
    check(response.status_code == 409, f"A suspended link accepted an apply with HTTP {response.status_code}")
    bench.step = "Resume the link"
    resumed = bench.api("POST", f"config/links/{link}/resume", 200, {"confirm": True})
    status = _status(bench, link, resumed["revision"]["uuid"])
    check(status == "applied", f"The resumed apply ended with status {status}")

    def described(text):
        return {kept: _database(description=text), extra: _database()}

    first = _send(bench, link, _document(described("first text")))
    second = _send(bench, link, _document(described("second text")))
    status = _status(bench, link, second)
    if status == "failed":
        # Coolify plans a file again as a new revision when the environment changed after the first plan.
        rows = bench.api("GET", f"config/links/{link}/revisions")
        status = _status(bench, link, rows[0]["uuid"]) if rows[0]["uuid"] != second else status
    check(status == "applied", f"The second of two quick applies ended with status {status}")
    status = _status(bench, link, first)
    check(status in ("applied", "superseded"), f"The first of two quick applies ended with status {status}")
    entries = _export(bench, environment, 2)["resources"].values()
    check("second text" in [entry.get("description") for entry in entries], "The last applied file did not win")

    removal = _send(bench, link, _document({kept: _database(description="second text")}))
    status = _status(bench, link, removal)
    check(status == "waiting_approval", f"A removal got status {status} instead of waiting for approval")
    _export(bench, environment, 2)
    _approve(bench, removal)
    wait(lambda: len(bench.api("GET", f"environments/{environment}/config/export")["resources"]) == 1,
         "the approved removal", 90)

    broken = _send(bench, link, _document({kept: _database(nonsense=True)}))
    status = _status(bench, link, broken)
    check(status == "failed", f"A file with an unknown key got status {status}")
    bench.step = "Retry the failed revision"
    retried = bench.api("POST", f"config/revisions/{broken}/retry", 202, {})
    check(retried["uuid"] != broken and retried["status"] == "failed", "The retry did not fail as a new revision")


def test_PRCG_12(bench):
    """Apply one file to two environments with their own overrides."""
    host(bench)
    project, production = _project(bench)
    shared, only = name(), name()
    document = _document({shared: _database(description="production text"), only: _database()})
    document["environments"]["staging"] = {"branch": "staging", "resources": {
        shared: {"description": "staging text"}, only: {"enabled": False}}}
    _apply(bench, _link(bench, project), document)
    _apply(bench, _link(bench, project, "staging"), document)
    bench.step = "Find the staging environment"
    rows = bench.api("GET", f"projects/{project}/environments")
    staging = next(row["uuid"] for row in rows if row["name"] == "staging")
    for environment, count, text in ((production, 2, "production text"), (staging, 1, "staging text")):
        entries = _export(bench, environment, count)["resources"].values()
        check(text in [entry.get("description") for entry in entries], f"One environment lacks its {text}")
        _unchanged(_plan(bench, environment, document), "the two-environment file")
