"""Open the Scaling page of an application with an additional server.

Nothing is deployed. The same page without the additional server is the
control, so only the additional server row differs.
"""

import re

from ..bench import CheckFailed, check, wait
from . import test_additional_servers as multi
from . import test_second_server as second
from .test_additional_servers import additional  # noqa: F401 (fixture)
from .test_build_server import builder  # noqa: F401 (fixture)
from .test_page_actions import _page_path
from .test_page_forms import visit
from .test_status import _uuid

SECTIONS = ("replicas", "load-balancer", "primary-server", "additional-servers")


def _sections(bench, page, path, wanted):
    visit(bench, page, path)

    def found():
        return [part for part in SECTIONS if page.locator(f"#{part}-section").filter(visible=True).count() == 1]

    try:
        wait(lambda: set(wanted) <= set(found()), "the sections of the Scaling page", 15)
    except CheckFailed:
        pass
    return found()


def test_PRPJ_40(bench, page, builder, additional):
    """Show the Scaling page after an additional server is added."""
    # Servers.svelte:297 binds removeOpen[id], which has no value yet, to
    # ModalConfirmation.svelte:134 open = $bindable(false).
    errors = []
    page.on("pageerror", lambda error: errors.append(
        (re.findall(r"svelte\.dev/e/([a-z_]+)", str(error)) or ["other"])[0]))
    where = second._where(bench, bench.server)
    app = "applications/" + bench.api("POST", "applications/dockerimage", 201, where | dict(
        docker_registry_image_name="nginx", docker_registry_image_tag="alpine", ports_exposes="80",
        autogenerate_domain=False, health_check_enabled=False))["uuid"]
    path = _page_path(where["project_uuid"], where["environment_uuid"], "application", _uuid(app)) + "/scaling"

    bench.step = "Open the Scaling page with one server"
    before = _sections(bench, page, path, SECTIONS[:3])
    check(before == list(SECTIONS[:3]) and not errors,
          f"Control failed. Sections with one server {before}, page errors {errors}")

    bench.step = "Add the additional server and open the Scaling page again"
    multi._attach(bench, app, additional)
    after = _sections(bench, page, path, SECTIONS)
    rows = len(bench.api("GET", app + "/destinations"))
    check(after == list(SECTIONS),
          f"Actual: {rows} servers assigned. Sections with one server {len(before)}, with an additional server "
          f"{len(after)}. Page errors {errors}")
