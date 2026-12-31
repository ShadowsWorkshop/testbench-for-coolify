"""Bounded user workflows. Only generated inputs go into replay artifacts."""
import json
import os
import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from playwright.sync_api import expect

from .bench import check, docker, token
from .deployment import containers, create, deploy, remove, response_at, set_marker, verify


class Inputs:
    def __init__(self, bench, case):
        self.bench = bench
        self.case = case
        self.seed = os.environ["FUZZ_SEED"]
        self.rng = random.Random(f"{self.seed}/{case}")
        self.rounds = int(os.environ["FUZZ_ROUNDS"])
        self.index = 0

    def step(self, action, **inputs):
        self.index += 1
        self.bench.step = f"{action} (seed {self.seed}, step {self.index})"
        with Path(f"results/{self.case}.jsonl").open("a") as out:
            print(json.dumps(dict(seed=self.seed, step=self.index, action=action, inputs=inputs)), file=out)

    def text(self, length):
        return "".join(self.rng.choices("abcXYZ09éß東京한글ΔЖمرحبا", k=length))


@pytest.fixture
def sample(bench, request):
    return Inputs(bench, request.node.name.removeprefix("test_").replace("_", "-"))


def check_project(row, expected):
    for field, value in expected.items():
        check(field in row and row[field] == value, f"Unexpected project {field}")


def test_FZ_01(bench, sample):
    initial = dict(name="QA #1 / Zürich", description="Owner's copy")
    sample.step("Create project", **initial)
    uuid = bench.api("POST", "projects", 201, initial)["uuid"]
    route = "projects/" + uuid
    expected = dict(initial, uuid=uuid)
    check_project(bench.api("GET", route), expected)
    edits = [dict(name="東京店"), dict(description=None), dict(name="Cafe\u0301 + R&D (EU)"),
             dict(description='Team "A"\nLine two'), dict(description="   "), dict(name="  QA  Lab  ")]
    for _ in range(sample.rounds):
        for length in (3, 254, 255, *sample.rng.choices(range(4, 254), k=5)):
            edits.extend([dict(name=sample.text(length)), dict(description=sample.text(length))])
    for edit in edits:
        sample.step("Apply partial project edit", **edit)
        expected.update({k: (v or "").strip() or None for k, v in edit.items()})
        check_project(bench.api("PATCH", route, 201, edit), expected)
        check_project(bench.api("GET", route), expected)
        rows = [p for p in bench.api("GET", "projects") if p["uuid"] == uuid]
        check(len(rows) == 1, "Edited project missing or duplicated in list")
        check_project(rows[0], expected)
    bench.api("DELETE", route)


def test_FZ_02(bench, sample):
    route = "projects/" + bench.project()
    before = bench.api("GET", "projects")
    invalid = [("name", "xy"), ("description", "x" * 256), ("name", "  A  ")]
    for _ in range(sample.rounds):
        invalid.extend(("name", sample.text(n)) for n in (1, 2, 256, 257))
        invalid.extend(("description", sample.text(n)) for n in (256, 257))
    for field, value in invalid:
        # Pair an invalid field with a valid change. Neither should be saved.
        data = dict(name="Valid " + sample.text(6), description="New description")
        data[field] = value
        for method, path in (("POST", "projects"), ("PATCH", route)):
            sample.step(f"Reject invalid {field} on {method}", **data)
            result = bench.api(method, path, 422, data)
            check(field in result.get("errors", {}), f"Missing validation error for {field}")
            check(bench.api("GET", "projects") == before, "Rejected edit changed the project list")
    bench.api("DELETE", route)


def test_FZ_03(bench, sample):
    route = "projects/" + bench.project()
    ready = Barrier(2)

    def save(edit):
        ready.wait(timeout=10)
        bench.api("PATCH", route, 201, edit)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for _ in range(8 * sample.rounds):
            fields = dict(name=sample.text(12), description=sample.text(40))
            sample.step("Save name and description concurrently", **fields)
            list(pool.map(save, [{key: value} for key, value in fields.items()]))
            check_project(bench.api("GET", route), fields)
    bench.api("DELETE", route)


def test_FZ_04(bench, sample):
    project = "projects/" + bench.project()
    route = project + "/environments"
    production, = bench.api("GET", route)
    expected = {production["uuid"]: "production"}
    actions = ("add", "rename", "delete")
    for i in range(24 * sample.rounds):
        editable = list(expected)[1:]
        action = actions[i] if i < 3 else sample.rng.choice(actions)
        if not editable:
            action = "add"
        label = f"Feature/{i}-{sample.text(5)}"
        normalized = label.lower().replace("/", "-")
        if action == "add":
            sample.step("Add environment", name=label)
            uuid = bench.api("POST", route, 201, {"name": label})["uuid"]
            check(uuid not in expected, "Reused an active environment UUID")
            expected[uuid] = normalized
        else:
            uuid = sample.rng.choice(editable)
            old = expected[uuid]
            if action == "rename":
                sample.step("Rename environment", old=old, name=label)
                bench.api("PATCH", route + "/" + uuid, 200, {"name": label})
                expected[uuid] = normalized
            else:
                sample.step("Delete environment", old=old)
                bench.api("DELETE", route + "/" + uuid)
                del expected[uuid]
            bench.api("GET", project + "/" + old, 404)
        rows = bench.api("GET", route)
        check(len(rows) == len(expected) and {r["uuid"]: r["name"] for r in rows} == expected,
              "Environment list diverged from the edit history")
        if action != "delete":
            found = bench.api("GET", project + "/" + normalized)
            check(found["uuid"] == uuid, "Environment lookup returned the wrong UUID")
    bench.api("DELETE", project)


def test_FZ_05(bench, sample):
    projects = ["projects/" + bench.project() for _ in range(2)]
    for i in range(4 * sample.rounds):
        label = f"Preview/{i}-{sample.text(6)}"
        alias = label.lower().replace("/", "-")
        sample.step("Create equivalent names in different projects", name=label, alias=alias)
        first, second = [bench.api("POST", p + "/environments", 201, {"name": label})["uuid"]
                         for p in projects]
        check(first != second, "Two projects shared an environment UUID")
        route = projects[0] + "/environments"
        before = bench.api("GET", route)
        sample.step("Reject duplicate normalized name", name=alias)
        bench.api("POST", route, 409, {"name": alias})
        check(bench.api("GET", route) == before, "Duplicate submission changed the environments")
        sample.step("Reuse deleted name without changing the other project", name=alias)
        bench.api("DELETE", route + "/" + first)
        new = bench.api("POST", route, 201, {"name": alias})["uuid"]
        check(new != first, "Recreated environment reused its old UUID")
        for project, uuid in zip(projects, (new, second)):
            check(bench.api("GET", project + "/" + alias)["uuid"] == uuid,
                  "Environment lookup crossed projects or returned a deleted record")
    for project in projects:
        bench.api("DELETE", project)


def test_FZ_06(bench, sample):
    project, app, _, marker = create(bench)
    route = f"applications/{app}/envs"
    values = ["0", "false", "cost $12.50", 'Team "blue" & owner\'s copy', "one\ntwo",
              "mode=dark #1", r"C:\Team Files\photos", "café 東京"]
    for _ in range(6 * sample.rounds):
        separator = sample.rng.choice(["=", " + ", "\n", " # ", "$", "'", '"'])
        values.append(sample.text(8) + separator + sample.text(10))
    expected = {f"BENCH_LITERAL_{i}": value for i, value in enumerate(values)}
    for key, value in expected.items():
        sample.step("Save literal variable", key=key, value=value)
        bench.api("POST", route, 201, dict(key=key, value=value, is_literal=True,
                  is_multiline="\n" in value, is_runtime=True, is_buildtime=False))
    sample.step("Read saved production variables")
    rows = [r for r in bench.api("GET", route) if r["key"] in expected and not r["is_preview"]]
    check(len(rows) == len(expected), "Unexpected count of production variables")
    for key, value in expected.items():
        check(any(r["key"] == key and r.get("value") == value for r in rows), f"API changed {key}")
    deploy(bench, app)
    endpoint = verify(bench, app, marker)
    sample.step("Read only fixture values inside the running container")
    container, = containers(app)
    read = "import json,os,sys; print(json.dumps([os.getenv(k) for k in sys.argv[1:]]))"
    actual = json.loads(docker("exec", container, "python", "-c", read, *expected))
    for (key, value), result in zip(expected.items(), actual, strict=True):
        check(value == result, f"Deployed value differs for {key}")
    remove(bench, project, app, endpoint)


def test_FZ_07(bench, page, sample):
    uuid = bench.project()
    route = "projects/" + uuid
    main = page.get_by_role("main")
    field = main.get_by_label("Name", exact=True)
    for i in range(4 * sample.rounds):
        width = (390, 1280)[i % 2]
        label = sample.rng.choice(["R&D", "Café", "東京", "QA #3"]) + " " + sample.text(8)
        sample.step("Rename in dashboard and search after reload", name=label, width=width)
        page.set_viewport_size({"width": width, "height": 844})
        page.goto(f"/project/{uuid}/edit")
        field.fill(label)
        page.get_by_role("button", name="Save changes").click()
        expect(page.get_by_role("heading", name=label, exact=True)).to_be_visible()
        page.reload()
        expect(field).to_have_value(label)
        check_project(bench.api("GET", route), dict(name=label))
        page.goto("/projects")
        main.get_by_placeholder("Search projects", exact=True).fill(label)
        expect(main.get_by_role("link", name="Open " + label, exact=True)).to_be_visible()
    bench.api("DELETE", route)


def test_FZ_08(bench, sample):
    project, app, _, marker = create(bench)
    route = "applications/" + app
    deploy(bench, app)
    endpoint = verify(bench, app, marker)
    live = containers(app)
    tag = f"unpublished-{sample.rng.randrange(10**9)}"
    sample.step("Deploy an unpublished tag over a live release", tag=tag)
    bench.api("PATCH", route, 200, {"docker_registry_image_tag": tag})
    check(bench.api("GET", route)["docker_registry_image_tag"] == tag, "Tag edit did not persist")
    failed = deploy(bench, app, expected="failed")
    sample.step("Check the original release after failed deployment", tag=tag)
    check(containers(app) == live, "Failed release replaced the live container")
    response = response_at(endpoint)
    check(response is not None and response.status_code == 200 and response.text == marker,
          "Previous release no longer serves its marker")
    bench.api("PATCH", route, 200, {"docker_registry_image_tag": "1"})
    updated = "repaired-" + sample.text(12)
    sample.step("Correct the tag and deploy a new marker", marker=updated)
    set_marker(bench, app, updated)
    recovered = deploy(bench, app)
    check(recovered["deployment_uuid"] != failed["deployment_uuid"], "Failed deployment ID reused")
    remove(bench, project, app, verify(bench, app, updated))


def test_FZ_09(bench, sample):
    project, app, _, _ = create(bench)
    route = "applications/" + app
    expected = dict(health_check_path="/ready", health_check_method="GET",
                    health_check_return_code=200, health_check_retries=3)

    def verify_settings():
        row = bench.api("GET", route)
        for field, value in expected.items():
            check(row.get(field) == value, f"Unexpected stored value for {field}")

    sample.step("Save initial health check settings", **expected)
    bench.api("PATCH", route, 200, expected)
    verify_settings()
    for _ in range(sample.rounds):
        edits = [
            dict(health_check_path=f"/api/v{sample.rng.randint(1, 99)}/ready"),
            dict(health_check_method=sample.rng.choice(["HEAD", "POST", "OPTIONS"])),
            dict(health_check_return_code=sample.rng.choice([100, 201, 204, 301, 599])),
            dict(health_check_retries=sample.rng.randint(4, 12)),
        ]
        sample.rng.shuffle(edits)
        for edit in edits:
            sample.step("Change one health check setting", **edit)
            bench.api("PATCH", route, 200, edit)
            expected.update(edit)
            verify_settings()
        for invalid in (99, 600):
            edit = dict(health_check_return_code=invalid, health_check_path="/unsaved")
            sample.step("Reject invalid status without saving the path", **edit)
            bench.api("PATCH", route, 422, edit)
            verify_settings()
    bench.api("DELETE", route)
    bench.api("DELETE", "projects/" + project)


def test_FZ_10(bench, sample):
    project, app, _, _ = create(bench)
    route = "applications/" + app
    memory = sample.rng.sample([128, 160, 192, 224, 256], 2)
    cpus = sample.rng.sample(["0.25", "0.5", "0.75", "1.0"], 2)
    previous = None
    for mib, cores in zip(memory, cpus):
        limits = dict(limits_memory=f"{mib}m", limits_cpus=cores)
        marker = f"limits-{mib}"
        sample.step("Save CPU and memory limits", **limits)
        bench.api("PATCH", route, 200, limits)
        set_marker(bench, app, marker)
        deploy(bench, app)
        endpoint = verify(bench, app, marker)
        sample.step("Compare saved limits with Docker", **limits)
        saved = bench.api("GET", route)
        check(saved["limits_memory"] == limits["limits_memory"], "Stored memory limit changed")
        check(float(saved["limits_cpus"]) == float(cores), "Stored CPU limit changed")
        container, = containers(app)
        check(container != previous, "New resource limits did not replace the container")
        previous = container
        actual = docker("inspect", "-f", "{{.HostConfig.Memory}} {{.HostConfig.NanoCpus}}", container)
        size, quota = map(int, actual.split())
        check(size == mib * 1024**2, f"Docker applied {size} bytes instead of {mib} MiB")
        check(quota == int(float(cores) * 10**9), f"Docker applied {quota} NanoCPUs instead of {cores} CPUs")
    remove(bench, project, app, endpoint)


def stored(bench, route, expected):
    row = bench.api("GET", route)
    for field, value in expected.items():
        check(field in row, f"Missing saved field {field}")
        check(type(row[field]) is type(value) and row[field] == value,
              f"Unexpected saved value or type for {field}")


def test_FZ_11(bench, sample):
    project, app, _, _ = create(bench)
    route = "applications/" + app
    for _ in range(sample.rounds):
        for length in (3, sample.rng.randint(4, 254), 255):
            fields = dict(description=sample.text(length), max_restart_count=sample.rng.randint(1, 20),
                          health_check_interval=sample.rng.randint(5, 120),
                          health_check_timeout=sample.rng.randint(1, 4))
            sample.step("Save application settings and read them back", **fields)
            bench.api("PATCH", route, 200, fields)
            stored(bench, route, fields)
    bench.api("DELETE", route)
    bench.api("DELETE", "projects/" + project)


def test_FZ_12(bench, sample):
    project, app, _, _ = create(bench)
    route = "applications/" + app
    for empty in ("", None):
        initial = dict(description=sample.text(16), max_restart_count=7, health_check_enabled=True)
        sample.step("Set nonempty fields before clearing", **initial)
        bench.api("PATCH", route, 200, initial)
        stored(bench, route, initial)
        edit = dict(description=empty, max_restart_count=0, health_check_enabled=False)
        sample.step("Clear text and save explicit zero and false", **edit)
        bench.api("PATCH", route, 200, edit)
        stored(bench, route, dict(edit, description=None))
    bench.api("DELETE", route)
    bench.api("DELETE", "projects/" + project)


def test_FZ_13(bench, sample):
    project, app, _, _ = create(bench)
    route = "applications/" + app
    editor = token("read,write")
    ready = Barrier(2)

    def save(edit, bearer):
        ready.wait(timeout=10)
        bench.api("PATCH", route, 200, edit, bearer=bearer)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for i in range(4 * sample.rounds):
            left = dict(description=sample.text(20))
            right = dict(max_restart_count=i + 1)
            sample.step("Save two fields concurrently from separate clients", left=left, right=right)
            list(pool.map(save, [left, right], [None, editor]))
            stored(bench, route, left | right)
    bench.api("DELETE", route)
    bench.api("DELETE", "projects/" + project)


def test_FZ_14(bench, sample):
    project, app, _, _ = create(bench)
    route = "applications/" + app
    editor = token("read,write")
    # Force the interleaving instead of depending on thread timing.
    sample.step("Open an application and prepare an unsaved edit")
    check(bench.api("GET", route, bearer=editor)["uuid"] == app, "Wrong application in editor")
    edit = dict(description=sample.text(18))
    sample.step("Delete while the editor is open")
    bench.api("DELETE", route)
    sample.step("Reject stale save and keep the application deleted", **edit)
    bench.api("PATCH", route, 404, edit, bearer=editor)
    bench.api("GET", route, 404)
    check(all(row["uuid"] != app for row in bench.api("GET", "applications")),
          "Deleted application reappeared in list")
    bench.api("DELETE", "projects/" + project)


def test_FZ_15(bench, sample):
    project, app, _, _ = create(bench)
    route = "applications/" + app
    stable = dict(health_check_path="/ready", max_restart_count=4, ports_exposes="8080")
    sample.step("Save settings that should survive later edits", **stable)
    bench.api("PATCH", route, 200, stable)
    for _ in range(sample.rounds):
        edit = dict(description=sample.text(25))
        for _ in range(3):
            sample.step("Resubmit the same partial edit", **edit)
            bench.api("PATCH", route, 200, edit)
            stored(bench, route, stable | edit | dict(docker_registry_image_tag="1"))
    bench.api("DELETE", route)
    bench.api("DELETE", "projects/" + project)


def test_FZ_16(bench, sample):
    project = bench.project()
    sample.step("Create a PostgreSQL resource before first start")
    data = dict(project_uuid=project, environment_name="production", server_uuid=bench.server,
                image="postgres:15.15-alpine", name="bench-database")
    route = "databases/" + bench.api("POST", "databases/postgresql", 201, data)["uuid"]
    for i in range(sample.rounds):
        fields = dict(postgres_db=f"bench_{i}", postgres_user=f"owner_{i}",
                      health_check_interval=sample.rng.randint(5, 60), health_check_start_period=0)
        sample.step("Save database names and health check values", **fields)
        bench.api("PATCH", route, 200, fields)
        stored(bench, route, fields)
        invalid = dict(postgres_db="discarded", health_check_interval=0)
        sample.step("Reject zero interval without changing database name", **invalid)
        bench.api("PATCH", route, 422, invalid)
        stored(bench, route, fields)
    bench.api("DELETE", route)
    bench.api("DELETE", "projects/" + project)


def test_FZ_17(bench, sample):
    project, app, _, _ = create(bench)
    route = f"applications/{app}/tags"
    suffix = sample.rng.randrange(100000)
    names = [f"  QA Team {suffix}  ", f"qa team {suffix}", "東京", "東京", "R&D + café"]
    expected = sorted([f"qa team {suffix}", "東京", "r&d + café"])
    sample.step("Attach repeated and mixed-case tags", tags=names)
    bench.api("POST", route, 201, dict(tag_names=names))
    rows = bench.api("GET", route)
    check(sorted(t["name"] for t in rows) == expected, "Tags changed or duplicated after normalization")
    sample.step("Attach the same tags in reverse order", tags=names[::-1])
    bench.api("POST", route, 201, dict(tag_names=names[::-1]))
    sample.step("Reject a partial tag batch", tags=["new tag", "x"])
    bench.api("POST", route, 422, dict(tag_names=["new tag", "x"]))
    check(bench.api("GET", route) == rows, "Repeated or rejected request changed the tag set")
    for tag in sorted(rows, key=lambda t: t["name"]):
        sample.step("Detach one tag", name=tag["name"])
        bench.api("DELETE", route + "/" + tag["uuid"])
        bench.api("DELETE", "tags/" + tag["uuid"])
    check(bench.api("GET", route) == [], "Detached tags remain on application")
    bench.api("DELETE", "applications/" + app)
    bench.api("DELETE", "projects/" + project)
