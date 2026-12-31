import re

from playwright.sync_api import expect

from .bench import check, name, open_screen


def test_UI_01(bench, page):
    bench.step = "Create enough projects for a second page"
    prefix = name()
    names = [f"{prefix}-{i:02}" for i in range(13)]
    other = bench.project()
    projects = [bench.api("POST", "projects", 201, {"name": label})["uuid"] for label in names]
    target = re.compile(r"/project/" + re.escape(projects[0]) + r"(?:[/?#]|$)")
    main = page.get_by_role("main")
    search = main.get_by_placeholder("Search projects", exact=True)

    bench.step = "Search and reverse the project grid, then open the last result"
    page.goto("/projects")
    search.fill(prefix.upper())
    grid = main.get_by_role("button", name="Grid view", exact=True)
    if grid.is_visible():
        grid.click()
    headings = main.locator("article:visible h2")
    expect(headings).to_have_text(names[:12])
    main.get_by_role("button", name="Sort", exact=True).click()
    page.get_by_role("button", name="Name Z–A", exact=True).click()
    expect(headings).to_have_text(list(reversed(names[1:])))
    main.get_by_role("button", name="Next page").click()
    expect(headings).to_have_text(names[:1])
    main.get_by_role("link", name="Open " + names[0], exact=True).click()
    expect(page).to_have_url(target)

    bench.step = "Open the same project from the filtered table"
    page.goto("/projects")
    search.fill(names[0])
    table = main.get_by_role("button", name="Table view", exact=True)
    if table.is_visible():
        table.click()
    links = main.get_by_role("link", name=re.compile("^" + prefix))
    expect(links).to_have_text(names[:1])
    links.click()
    expect(page).to_have_url(target)
    for project in [*projects, other]:
        bench.api("DELETE", "projects/" + project)


def test_UI_08(bench, page):
    project = bench.project()
    route = "projects/" + project
    expected = bench.api("GET", route)["name"]
    main = page.get_by_role("main")
    field = main.locator('form input[name="name"]') if bench.php else main.get_by_label("Name", exact=True)
    for width in (1280, 390):
        bench.step = f"Open project settings at {width}px"
        page.set_viewport_size({"width": width, "height": 844})
        open_screen(page, f"/project/{project}/edit")
        bench.step = f"Find the project name field at {width}px"
        expect(field).to_be_visible()
        bench.step = f"Match initial project name to API at {width}px"
        expect(field).to_have_value(expected)
        bench.step = f"Discard a project rename at {width}px"
        draft = name()
        field.fill(draft)
        expect(field).to_have_value(draft)
        page.get_by_role("button", name="Reset", exact=True).click()
        bench.step = f"Verify Reset restored the original name at {width}px"
        expect(field).to_have_value(expected)
        check(bench.api("GET", route)["name"] == expected, "Reset persisted an edit")

        bench.step = f"Save a project rename at {width}px and verify after reload"
        expected = name()
        field.fill(expected)
        page.get_by_role("button", name="Save changes").click()
        expect(page.get_by_role("heading", name=expected, exact=True)).to_be_visible()
        bench.step = f"Verify saved project name after reload at {width}px"
        page.reload()
        expect(field).to_have_value(expected)
        check(bench.api("GET", route)["name"] == expected, "Saved name missing from API")
    bench.api("DELETE", route)
