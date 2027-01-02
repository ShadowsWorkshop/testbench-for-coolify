"""Check secret references against a runner-local Vault stand-in."""

from hashlib import sha256
from time import monotonic

from ..bench import CheckFailed, check, name, wait
from ..deployment import containers, encoded, queue
from ..running import inspect
from .test_image_reports import run
from .test_running_variables import ref, shared
from .test_secret_links import PYTHON, _app, _env, _link, provider


def _release(bench, route, deadline):
    app = route.split("/")[1]
    deployment = queue(bench, app)
    bench.step = "Wait for the deployment result"

    def terminal():
        row = bench.api("GET", "deployments/" + deployment)
        return row if row["status"] in ("finished", "failed", "cancelled-by-user") else None

    try:
        return wait(terminal, "a terminal deployment result", max(1, int(deadline - monotonic())))
    except CheckFailed:
        raise CheckFailed("Actual: the deployment did not report a terminal result within the probe time limit") from None


def _running(route, deadline):
    def current():
        rows = [row for cid in containers(route.split("/")[1]) if (row := inspect(cid)) and row["State"]["Running"]]
        return rows[0] if len(rows) == 1 else None

    try:
        return wait(current, "one running container for the application", max(1, int(deadline - monotonic())))
    except CheckFailed:
        raise CheckFailed("Actual: the deployment did not leave one running application container") from None


def _value(container, key):
    return next((entry[len(key) + 1:] for entry in container["Config"]["Env"] if entry.startswith(key + "=")), None)


def _build_digest(container):
    return run("docker", "exec", container["Id"], "cat", "/probe-build", timeout=5,
               failure="Actual: the running image did not contain the build result")


def test_PRPH_12(bench, provider):
    """Removing the last source must not silently deploy a former secret as literal text."""
    route = _app(bench)
    value, reference = name(), "{{vault.PROBE_LINKED}}"
    deadline = monotonic() + 55
    _link(bench, provider, route, {"PROBE_LINKED": value})
    bench.api("POST", route + "/envs", 201, {"key": "PROBE_LINKED", "value": reference,
                                             "is_literal": True, "is_runtime": True, "is_buildtime": False})
    check(_release(bench, route, deadline)["status"] == "finished", "Actual: the deployment with the linked source failed")
    old = _running(route, deadline)
    check(_value(old, "PROBE_LINKED") == value, "Actual: the control container did not receive the linked value")

    bench.step = "Remove the last source while keeping the saved reference"
    bench.api("DELETE", route + "/secret-manager", 200)
    result = _release(bench, route, deadline)
    bench.step = "Check that the old release stays up when its source is missing"
    if result["status"] == "finished":
        current = _running(route, deadline)
        actual = "the new container received the reference text" if _value(current, "PROBE_LINKED") == reference else "the deployment finished without the source"
        check(False, f"Expected deployment to stop because the source is missing. Actual: {actual}.")
    check(result["status"] == "failed", "Actual: the deployment was cancelled instead of reporting a missing source")
    check("no secret manager source is configured" in str(result.get("logs", "")).lower(),
          "Actual: the deployment failed without identifying the missing secret source")
    same = inspect(old["Id"])
    check(same and same["State"]["Running"] and _value(same, "PROBE_LINKED") == value,
          "Actual: the failed deployment did not keep the working release")


def test_PRPH_13(bench, provider):
    """Rebuild when Vault changes a build secret read through a team variable."""
    dockerfile = f'''FROM {PYTHON}
RUN --mount=type=secret,id=PROBE_BUILD,required=true python -c "from hashlib import sha256; from pathlib import Path; Path('/probe-build').write_text(sha256(Path('/run/secrets/PROBE_BUILD').read_bytes()).hexdigest())"
CMD ["sleep", "86400"]
'''
    route = _app(bench, "dockerfile", dockerfile=encoded(dockerfile), use_build_secrets=True, ports_exposes="8080")
    old, new = name(), name()
    deadline = monotonic() + 58
    path = _link(bench, provider, route, {"PROBE_LINKED": old})
    alias = "BUILD_ALIAS_" + name().removeprefix("bench-").upper()
    shared(bench, "team", alias, "{{vault.PROBE_LINKED}}")
    bench.api("POST", route + "/envs", 201, {"key": "PROBE_BUILD", "value": ref("team", alias),
                                             "is_buildtime": True, "is_runtime": False})
    _env(bench, route, "PROBE_RUNTIME", remote="PROBE_LINKED")

    check(_release(bench, route, deadline)["status"] == "finished", "Actual: the first build did not finish")
    first = _running(route, deadline)
    original = sha256(old.encode()).hexdigest()
    check(_build_digest(first) == original and _value(first, "PROBE_RUNTIME") == old,
          "Actual: the first image or its runtime did not receive the initial provider value")

    bench.step = "Change only the value at the provider and deploy again"
    provider[1][path] = {"PROBE_LINKED": new}
    check(_release(bench, route, deadline)["status"] == "finished", "Actual: the deployment after the provider change did not finish")
    current = _running(route, deadline)
    check(_value(current, "PROBE_RUNTIME") == new, "Actual: the new release did not receive the changed value at runtime")
    actual = _build_digest(current)
    result = "the image kept the old build value" if actual == original else "the image contains an unexpected build value"
    check(actual == sha256(new.encode()).hexdigest(),
          f"Expected the build to use the same updated secret as the runtime. Actual: {result}.")
