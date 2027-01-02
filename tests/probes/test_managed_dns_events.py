"""Check recovery after an automatic managed DNS record could not be created."""

from unittest.mock import patch

from ..bench import CheckFailed, check, name, wait
from . import test_dns as provider


def test_PRPH_09(bench):
    """Create a missing record when the user saves a domain again after a rate limit."""
    # The hunt job does not need the application fixture image to run the provider.
    with patch.object(provider, "IMAGE", "python:3.12.11-alpine3.22"):
        provider._start(bench)
    app = provider._app(bench)
    control, affected, recovery = name(), name(), name()
    route = f"applications/{app}/dns"

    def url(label):
        return f"http://{label}.{provider.ZONE}"

    def shown(label):
        return any(row.get("hostname") == f"{label}.{provider.ZONE}"
                   for row in bench.api("GET", route)["hostnames"])

    bench.step = "Save a control domain and verify its automatic DNS record"
    provider._domains(bench, app, url(control))
    address = provider._address(bench, app)
    wait(lambda: provider._values(control) == [address], "the automatic control record", 18)

    try:
        bench.step = "Save a second domain while the provider rate-limits one create request"
        provider._control("/mode", limit=1)
        provider._domains(bench, app, url(control), url(affected))
        wait(lambda: provider._state()["limited"] == 1, "one rate-limited create request", 18)
        check(shown(affected), "Actual: the rate-limited domain was not saved in Coolify")

        bench.step = "Save the same domains again after the provider recovers"
        provider._domains(bench, app, url(control), url(affected))

        bench.step = "Check that the recovered provider accepts a new automatic record"
        provider._domains(bench, app, url(control), url(affected), url(recovery))
        wait(lambda: provider._values(recovery) == [address], "a new automatic record after recovery", 18)
        check(provider._values(control) == [address], "Actual: the original working record changed")

        bench.step = "Check for the record of the saved domain that hit the rate limit"
        try:
            wait(lambda: provider._values(affected) == [address], "the record that was initially rate-limited", 15)
        except CheckFailed:
            actual = "the provider still has no record" if not provider._values(affected) else "the provider has an unexpected record"
            raise CheckFailed(f"Expected the saved domain to get its record after saving again. Actual: {actual}.") from None
    finally:
        provider._control("/mode")
