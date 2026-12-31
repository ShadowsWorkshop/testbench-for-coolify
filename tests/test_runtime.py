from concurrent.futures import ThreadPoolExecutor

from playwright.sync_api import expect

from .bench import check, docker, name, wait
from .deployment import create, queue, remove, verify, wait_for_deployment
from .workloads import healthy


def test_GO_03(bench, page):
    bench.step = "Store mixed-case and Unicode project data"
    prefix = name()
    labels = [f"{prefix} {suffix}" for suffix in ("Café + Köln", "alpha #2", "Bravo (東京)")]
    projects = []
    for label in labels:
        uuid = bench.api("POST", "projects", 201, {"name": label})["uuid"]
        projects.append((uuid, label))

    def check_projects():
        rows = bench.api("GET", "projects")
        found = [(p["uuid"], p["name"]) for p in rows if p["name"].startswith(prefix)]
        check(found == projects, "Project IDs, values or creation order changed")
        page.goto("/projects")
        main = page.get_by_role("main")
        main.get_by_placeholder("Search projects", exact=True).fill(prefix.upper())
        grid = main.get_by_role("button", name="Grid view", exact=True)
        if grid.is_visible():
            grid.click()
        expect(main.locator("article:visible h2")).to_have_text([labels[1], labels[2], labels[0]])
        main.get_by_placeholder("Search projects", exact=True).fill("CAFÉ + KÖLN")
        expect(main.locator("article:visible h2")).to_have_text(labels[:1])

    bench.step = "Check API order, dashboard sorting and Unicode search before restart"
    check_projects()
    bench.step = "Restart only Coolify and wait for a new healthy process"
    previous = healthy("coolify")
    docker("restart", "-t", "15", "coolify")
    healthy("coolify", previous)
    bench.step = "Verify project identity, sorting and Unicode search after restart"
    check_projects()
    for uuid, _ in projects:
        bench.api("DELETE", "projects/" + uuid)


def test_GO_04(bench):
    changes = {bench.project(): name() for _ in range(4)}
    project, app, _, marker = create(bench)
    deployment = queue(bench, app)
    bench.step = "Wait for the fixture deployment to start"

    def active():
        status = bench.api("GET", "deployments/" + deployment)["status"]
        check(status in ("queued", "in_progress"), "Deployment ended before concurrent writes")
        return status == "in_progress"

    wait(active, "deployment in progress", 120)
    bench.step = "Rename four independent projects during deployment"
    with ThreadPoolExecutor(max_workers=4) as pool:
        writes = [pool.submit(bench.api, "PATCH", "projects/" + uuid, 201, {"name": label})
                  for uuid, label in changes.items()]
        for write in writes:
            write.result()

    wait_for_deployment(bench, deployment)
    endpoint = verify(bench, app, marker)
    bench.step = "Verify each concurrent write against its original project ID"
    for uuid, label in changes.items():
        check(bench.api("GET", "projects/" + uuid)["name"] == label, "Project rename was lost")
    remove(bench, project, app, endpoint)
    for uuid in changes:
        bench.api("DELETE", "projects/" + uuid)
