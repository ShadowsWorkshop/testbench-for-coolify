"""Small, independent edit histories on a disposable production installation."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from urllib.parse import quote

import pytest

from ci.hunt import HUNTS, TRIALS, sequence, shortest
from ci.images import PHP_VERSION
from .bench import CheckFailed, check, name

OUT = Path("results")


def destination(bench, project):
    if bench.server is None:
        bench.server = next(s["uuid"] for s in bench.api("GET", "servers") if s["name"] == "localhost")
    return dict(project_uuid=project, environment_name="production", server_uuid=bench.server)


def create_target(bench, domain):
    project = bench.project()
    bench.step = f"Prepare fresh {domain} for edits"
    root = "projects/" + project
    if domain == "project":
        return root, root
    if domain == "environment":
        path = root + "/environments"
        bench.api("POST", path, 201, dict(name="qa-blue"))
        env = bench.api("POST", path, 201, dict(name="preview"))["uuid"]
        return path + "/" + env, root + "/" + env
    data = dict(name=name(), **destination(bench, project))
    if domain == "database":
        data.update(image="postgres:15.15-alpine")
        route = "databases/" + bench.api("POST", "databases/postgresql", 201, data)["uuid"]
    else:
        data.update(docker_registry_image_name="localhost:5000/testbench", docker_registry_image_tag="1",
                    ports_exposes="8080", autogenerate_domain=False)
        route = "applications/" + bench.api("POST", "applications/dockerimage", 201, data)["uuid"]
    return route, route


def verify(row, expected):
    for key, value in expected.items():
        check(key in row, f"Expected {key} after save, field missing")
        actual = row[key]
        # Only generated values and field types are publishable, never arbitrary response text.
        if type(value) is not type(actual):
            raise CheckFailed(f"Expected {key} type {type(value).__name__}, got {type(actual).__name__}")
        check(actual == value, f"Expected saved {key} to match edit history, got a different value")


def patch_pair(bench, route, status, fields):
    ready = Barrier(2)

    def send(edit):
        ready.wait(timeout=10)
        bench.api("PATCH", route, status, edit)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(send, fields))


def variable_rows(bench, route):
    rows = {}
    for row in bench.api("GET", route):
        if row["key"] not in ("BENCH_A", "BENCH_B"):
            continue
        key = (row["key"], row["is_preview"])
        check(key not in rows, "Duplicate variable in one scope")
        rows[key] = row
    check(len(rows) == 4, "Expected two variables with one preview copy each")
    return rows


def variable_trial(bench, route, steps, results):
    initial = dict(comment="initial", is_runtime=True, is_buildtime=True)
    for key in ("BENCH_A", "BENCH_B"):
        bench.api("POST", route, 201, dict(key=key, value="fixture", **initial))
    rows = variable_rows(bench, route)
    expected = {key: dict(initial, uuid=row["uuid"]) for key, row in rows.items()}
    for key, row in rows.items():
        verify(row, expected[key])

    for step in steps:
        action = step["action"]
        status = step.get("status") or 201
        event = dict(action=action)
        results.append(event)
        if action == "bulk":
            changes = step["data"]
            bench.api("PATCH", route + "/bulk", status, dict(data=changes))
        elif action == "parallel":
            changes = step["fields"]
            patch_pair(bench, route, status, changes)
        else:
            changes = [step["fields"]]
            bench.api(action.upper(), route, status, step["fields"])

        rows = variable_rows(bench, route)
        check(rows.keys() == expected.keys(), "Variable keys or preview scopes changed")
        if step.get("check_first"):
            # Bulk writes may commit valid items before a later validation error.
            # Compare the behavior across profiles and reject any partially applied item.
            first = changes[0]
            key = (first["key"], first.get("is_preview", False))
            applied = rows[key]["comment"] == first["comment"]
            event["first_saved"] = applied
            changes = [first] if applied else []
        elif status >= 400:
            changes = []
        for change in changes:
            target = expected[change["key"], change.get("is_preview", False)]
            for field in initial:
                if field in change:
                    target[field] = change[field]
        for key, row in rows.items():
            verify(row, expected[key])
        # Only publish generated metadata after verification. Never include values or IDs.
        event["status"] = status
        event["saved"] = [{field: expected[key][field] for field in initial} for key in sorted(expected)]


def docker_trial(bench, steps, results):
    base = destination(bench, bench.project())
    bench.step = "Create stopped Docker applications and check saved settings"
    for step in steps:
        kind = step["action"]
        event = dict(action=kind)
        results.append(event)
        invalid = step["invalid"]
        status = 422 if invalid else 201
        data = base | dict(name=name(), autogenerate_domain=False) | step["fields"]
        answer = bench.api("POST", f"applications/{kind}", status, data)
        if invalid:
            check(invalid in (answer.get("errors") or {}), f"Expected a field error for {invalid}")
            event["invalid"] = invalid
        else:
            check(answer.get("uuid"), "Creation did not return an application UUID")
            row = bench.api("GET", "applications/" + answer["uuid"])
            expected = step["expected"]
            # Report known fixture values only. Never log the full application response.
            ports = row.get("ports_exposes")
            if ports in ("80", "443", "3000", "8080") and ports != expected["ports_exposes"]:
                raise CheckFailed(f"Expected ports {expected['ports_exposes']}, GET returned {ports}")
            if expected.get("docker_registry_image_tag") == "0":
                check(row.get("docker_registry_image_tag") != "latest", "GET returned latest instead of tag 0")
            verify(row, dict(uuid=answer["uuid"], name=data["name"], build_pack=kind) | expected)
            event["saved"] = {key: row[key] for key in expected}
        event["status"] = status


def run_trial(bench, domain, steps, results):
    # Each attempt gets new IDs. Leave teardown to the disposable runner so a cleanup
    # job cannot race a later attempt or hide the original assertion.
    if domain == "docker":
        return docker_trial(bench, steps, results)
    write, read = create_target(bench, domain)
    if domain == "variables":
        return variable_trial(bench, write + "/envs", steps, results)
    before = bench.api("GET", read)
    keys = {key for step in steps for key in fields_in(step)}
    expected = {key: before[key] for key in keys if key in before}
    deleted_write = deleted_read = None
    for step in steps:
        action = step["action"]
        event = {"action": action}
        results.append(event)
        if action == "delete":
            bench.api("DELETE", write)
            bench.api("GET", read, 404)
            deleted_write, deleted_read = write, read
            event["status"] = 404
            continue
        if action == "recreate":
            parent = write.rsplit("/", 1)[0]
            uuid = bench.api("POST", parent, 201, dict(name=step["name"]))["uuid"]
            write = parent + "/" + uuid
            read = deleted_read.rsplit("/", 1)[0] + "/" + uuid
            check(read != deleted_read, "Recreated resource reused deleted UUID")
            bench.api("GET", deleted_read, 404)
            expected = dict(name=step["name"].lower() if domain == "environment" else step["name"])
            event["status"] = 201
        elif action == "stale_patch":
            bench.api("PATCH", deleted_write, 404, step["fields"])
            bench.api("GET", deleted_read, 404)
            event["status"] = 404
        else:
            fields = step["fields"]
            status = step.get("status") or (201 if domain == "project" else 200)
            if action == "rename_lookup":
                old_name = expected["name"]
            if action == "parallel":
                patch_pair(bench, write, status, fields)
                fields = fields[0] | fields[1]
            else:
                try:
                    answer = bench.api("PATCH", write, status, fields)
                except CheckFailed as error:
                    if status == 422 and "name" in fields and not fields["name"].strip():
                        saved = bench.api("GET", read)
                        event["name_unchanged"] = saved.get("name") == expected["name"]
                        if "name" in saved and not (saved["name"] or "").strip():
                            raise CheckFailed(f"{error}. GET confirmed a blank name was saved") from error
                        if not event["name_unchanged"]:
                            raise CheckFailed(f"{error}. GET confirmed the old name changed") from error
                    if domain == "environment" and status == 409:
                        # Distinguish an unexpected status from a persisted duplicate.
                        envs = bench.api("GET", write.rsplit("/", 1)[0])
                        count = sum(e["name"] == "qa-blue" for e in envs)
                        event["qa_blue_count"] = count
                        if count > 1:
                            raise CheckFailed(f"{error}. Found {count} environments named qa-blue") from error
                    raise
                if status == 422:
                    errors = answer.get("errors") or {}
                    event["invalid"] = sorted(k for k in fields if k in errors)
                    check(event["invalid"], "Expected field errors for the rejected edit, got none")
            event["status"] = status
            if status < 300:
                for key, value in fields.items():
                    if isinstance(value, str):
                        value = value.strip() or None
                    if domain == "environment" and key == "name":
                        value = value.lower().replace("/", "-")
                    expected[key] = value

        row = bench.api("GET", read)
        check(row.get("uuid") == read.rsplit("/", 1)[1], "Read returned a different resource")
        verify(row, expected)
        if action == "rename_lookup":
            root = read.rsplit("/", 1)[0] + "/"
            found = bench.api("GET", root + quote(expected["name"], safe=""))
            check(found.get("uuid") == row["uuid"], "New environment link resolved to another UUID")
            bench.api("GET", root + quote(old_name, safe=""), 404)
        if domain == "environment":
            names = [e["name"] for e in bench.api("GET", write.rsplit("/", 1)[0])]
            check(len(names) == len(set(names)), "Expected unique environment names, found duplicates")
            check(names.count(row["name"]) == 1, "Environment list disagrees with detail")
        # Record only field types and values known to equal generated inputs.
        event["types"] = {key: type(row[key]).__name__ for key in fields_in(step) if key in row}
        if event["status"] < 300:
            event["saved"] = {key: row[key] for key in fields_in(step)}


def fields_in(step):
    fields = step.get("fields", {})
    if isinstance(fields, list):
        return fields[0] | fields[1]
    return fields


def write_issue(case, seed, trial, steps, error, reduced):
    domain, title = HUNTS[case]
    setup = {
        "project": "Edit the new project by UUID.",
        "environment": "Add `qa-blue` and `preview`. Edit `preview` by UUID.",
        "application": "Create a Docker image app using `localhost:5000/testbench:1` on port 8080. Leave it stopped.",
        "docker": "Use the localhost server and the production environment. Disable automatic domains.",
        "variables": "Create a stopped Docker image app. Add BENCH_A and BENCH_B with value `fixture`, "
                     "comment `initial` and both runtime and build flags enabled.",
        "database": "Create a PostgreSQL database using `postgres:15.15-alpine`. Leave it stopped.",
    }[domain]
    profile = f"PHP {PHP_VERSION}" if os.environ["CLUSTER"] == "php" else "Go"
    label = "Shortest reproduced subsequence" if reduced else "Original failing prefix (replay unconfirmed)"
    example = json.dumps(reduced or steps, ensure_ascii=False, indent=2)
    extra = ""
    if case in ("H-45", "H-46"):
        extra = " For `stale_patch`, PATCH the deleted UUID and verify the replacement is unchanged."
    elif case == "H-42":
        extra = " For `rename_lookup`, GET by the new name and check that the old name returns 404."
    elif domain == "docker":
        extra = (" POST each set of fields to `/applications/{action}` with a fresh name, project UUID, "
                 "server UUID and environment. Expect 422 for the indicated invalid field, otherwise 201. "
                 "GET the new application by UUID and compare the expected fields.")
    elif domain == "variables":
        extra = " Use `/applications/{uuid}/envs` and PATCH `/applications/{uuid}/envs/bulk` for batches. Check both scopes."
    (OUT / f"{case}-issue.md").write_text(
        f"## {case} · {title}\n\n{profile} / {os.environ['DATABASE']} / `{os.environ['DIGEST']}`\n\n"
        f"Testbench `{os.environ['GITHUB_SHA']}`, seed `{seed}`, trial {trial + 1}.\n\n"
        f"1. Start a fresh seeded instance and create a project. {setup}\n"
        f"2. Apply these actions in order. Read the resource after each edit.{extra}\n"
        f"3. Alternatively dispatch the workflow with `{case}-replay.json` from this artifact.\n\n"
        f"### {label}\n\n~~~json\n{example}\n~~~\n\n"
        "### Expected\n\nSuccessful edits persist exactly, omitted fields stay unchanged and rejected edits "
        "leave the rejected item intact. A null status uses the default successful PATCH code "
        "(201 for projects and variables, 200 otherwise).\n\n"
        f"### Observed\n\n{error}\n"
    )


@pytest.mark.parametrize("case", list(HUNTS))
def test_hunt(bench, case):
    seed = os.environ["FUZZ_SEED"]
    domain, title = HUNTS[case]
    trials = [sequence(seed, case, i) for i in range(TRIALS)]
    (OUT / f"{case}.json").write_text(json.dumps(trials))
    observations = []
    try:
        for i, steps in enumerate(trials):
            bench.step = f"{title} (trial {i+1}, seed {seed})"
            results = []
            observations.append(results)
            try:
                run_trial(bench, domain, steps, results)
            except CheckFailed as error:
                prefix = steps[:len(results)]

                def reproduces(candidate):
                    replay = []
                    try:
                        run_trial(bench, domain, candidate, replay)
                    except CheckFailed as other:
                        return len(replay) == len(candidate) and str(error) == str(other)
                    return False

                reduced = None
                if prefix:
                    try:
                        reduced = shortest(prefix, reproduces)
                    except Exception:
                        # A failed diagnostic must never replace the original failure.
                        reduced = None
                write_issue(case, seed, i, prefix, error, reduced)
                bench.step = f"{title} (trial {i+1}, step {len(results)}, seed {seed})"
                raise
    finally:
        (OUT / f"{case}-observed.json").write_text(json.dumps(observations, sort_keys=True))
