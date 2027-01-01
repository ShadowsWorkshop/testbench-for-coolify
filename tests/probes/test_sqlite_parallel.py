"""Check what two users save when they send requests at the same time."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from httpx import RequestError

from ..bench import check, name, wait
from ..deployment import create, queue
from ..running import host
from .test_projects import _app as _stopped_app
from .test_status import _app, _location


def test_PRSX_81(bench):
    """Record one deployment per application when two users deploy to the same server."""
    where = _location(bench)
    apps = [_app(bench, where | {"name": name()}).split("/")[-1] for _ in range(2)]
    bench.step = "Deploy two different applications at the same time"
    replies = _parallel_writes(bench, ("POST", "deploy", {"uuid": apps[0]}),
                               ("POST", "deploy", {"uuid": apps[1]}), expected=(200, 200))

    bench.step = "Match each deployment to its application history"
    ids = []
    for index, (app, reply) in enumerate(zip(apps, replies, strict=True), 1):
        rows = reply.json().get("deployments") or []
        check(len(rows) == 1, f"Application {index} received {len(rows)} deployment records, expected one")
        check(rows[0].get("resource_uuid") == app, f"Deployment {index} targeted the wrong application")
        deployment = rows[0].get("deployment_uuid")
        check(deployment, f"Application {index} received no deployment ID")
        ids.append(deployment)
        history = bench.api("GET", "deployments/applications/" + app)
        saved = history.get("deployments") or []
        check(len(saved) == 1, f"Application {index} has {len(saved)} deployments, expected one")
        check(saved[0]["deployment_uuid"] == deployment, f"Application {index} saved the wrong deployment")
    check(ids[0] != ids[1], "Two different applications received the same deployment ID")


def test_PRSX_82(bench):
    """Save two batches with one common new variable and one different variable each."""
    route = _stopped_app(bench) + "/envs"
    common = dict(key="BENCH_COMMON", value="same")
    left = dict(key="BENCH_LEFT", value="first")
    right = dict(key="BENCH_RIGHT", value="second")
    bench.step = "Save two batches that start with the same new variable"
    _parallel_writes(bench, ("PATCH", route + "/bulk", {"data": [common, left]}),
                     ("PATCH", route + "/bulk", {"data": [common, right]}), expected=(201, 201))

    bench.step = "Check each production value and count the production and preview copies"
    saved = bench.api("GET", route)
    for label, item in (("Common", common), ("First", left), ("Second", right)):
        rows = [row for row in saved if row["key"] == item["key"]]
        production = [row for row in rows if not row["is_preview"]]
        previews = len(rows) - len(production)
        check(len(production) == 1, f"{label} variable has {len(production)} production rows, expected one")
        check(previews == 1, f"{label} variable has {previews} preview rows, expected one")
        check(production[0].get("value") == item["value"], f"{label} variable lost its production value")


def test_PRSX_83(bench):
    """Keep an application edit and the deployment log when a user saves during deployment."""
    host(bench)
    _, app, _, _ = create(bench)
    deployment = "deployments/" + queue(bench, app)
    route = "applications/" + app

    def progress():
        row = bench.api("GET", deployment)
        check(row["status"] in ("queued", "in_progress", "finished"), "Deployment did not succeed")
        return row

    def writing():
        row = progress()
        check(row["status"] != "finished", "Deployment finished before the edit could start")
        if row["status"] == "in_progress":
            return json.loads(row.get("logs") or "[]")

    def finished():
        row = progress()
        return row if row["status"] == "finished" else None

    bench.step = "Wait for the first log entries of the active deployment"
    before = wait(writing, "an active deployment with log entries", 40)
    bench.step = "Change the application description while the deployment runs"
    description = name()
    bench.api("PATCH", route, 200, {"description": description})

    bench.step = "Check that the finished deployment kept the edit and appended log entries"
    row = wait(finished, "the deployment to finish", 70)
    after = json.loads(row.get("logs") or "[]")
    check(after[:len(before)] == before, "Deployment lost or changed earlier log entries")
    check(len(after) > len(before), "Deployment finished without adding any more log entries")
    check(bench.api("GET", route)["description"] == description, "Deployment lost the saved description")


def _parallel_writes(bench, first, second, expected):
    gate = Barrier(2, timeout=10)

    def send(operation):
        method, path, data = operation
        gate.wait()
        try:
            return bench.http.request(method, path, json=data)
        except RequestError as error:
            return type(error).__name__

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(send, (first, second)))
    results = tuple(reply if isinstance(reply, str) else reply.status_code for reply in replies)
    check(results == expected, f"Parallel writes expected HTTP {expected}, got {results}")
    return replies


def test_PRSX_91(bench):
    """Save a name and description changed at the same time."""
    project = f"projects/{bench.project()}"
    original, renamed = name(), name()
    bench.step = "Create an environment to edit"
    env = bench.api("POST", project + "/environments", 201, {"name": original})["uuid"]
    route = project + "/environments/" + env
    description = "Parallel description"

    bench.step = "Rename the environment and change its description at the same time"
    _parallel_writes(bench, ("PATCH", route, {"name": renamed}),
                     ("PATCH", route, {"description": description}), expected=(200, 200))

    bench.step = "Check both changes on one environment"
    rows = bench.api("GET", project)["environments"]
    matching = [row for row in rows if row["uuid"] == env or row["name"] in (original, renamed)]
    check(len(matching) == 1, f"Expected one edited environment, got {len(matching)}")
    row = matching[0]
    check(row["uuid"] == env, "Expected one environment with the original ID, got 0")
    actual = row["name"], row["description"]
    check(actual == (renamed, description), f"Expected {(renamed, description)!r}, got {actual!r}")


def test_PRSX_92(bench):
    """Add one tag and remove another from the same application."""
    route = _stopped_app(bench) + "/tags"
    removed, added = name(), name()
    bench.step = "Attach the first tag"
    tags = bench.api("POST", route, 201, {"tag_name": removed})
    old = [row for row in tags if row["name"] == removed]
    check(len(old) == 1, f"Expected one tag to remove, got {len(old)}")

    bench.step = "Attach a new tag and remove the first tag at the same time"
    _parallel_writes(bench, ("POST", route, {"tag_name": added}),
                     ("DELETE", route + "/" + old[0]["uuid"], None), expected=(201, 200))

    bench.step = "Check the tag list after both changes"
    names = [row["name"] for row in bench.api("GET", route)]
    counts = names.count(added), names.count(removed), len(names)
    check(counts == (1, 0, 1), f"Expected tag counts (added, removed, total) (1, 0, 1), got {counts}")


def test_PRSX_93(bench):
    """Create two projects with one production environment each."""
    names = name(), name()
    bench.step = "Create two projects at the same time"
    replies = _parallel_writes(bench, ("POST", "projects", {"name": names[0]}),
                               ("POST", "projects", {"name": names[1]}), expected=(201, 201))
    ids = [reply.json()["uuid"] for reply in replies]
    check(len(set(ids)) == 2, f"Expected two distinct project IDs, got {len(set(ids))}")

    bench.step = "Check both projects and their production environments"
    rows = bench.api("GET", "projects")
    for title, uuid in zip(names, ids, strict=True):
        matching = [row for row in rows if row["name"] == title or row["uuid"] == uuid]
        check(len(matching) == 1, f"Expected one project named {title}, got {len(matching)}")
        matches = int(matching[0]["name"] == title and matching[0]["uuid"] == uuid)
        check(matches == 1, f"Expected one matching name and ID for {title}, got {matches}")
        environments = bench.api("GET", f"projects/{uuid}/environments")
        counts = sum(row["name"] == "production" for row in environments), len(environments)
        check(counts == (1, 1), f"Project {title} expected environment counts (production, total) (1, 1), got {counts}")
