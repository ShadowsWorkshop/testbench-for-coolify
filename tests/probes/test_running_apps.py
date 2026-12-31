from ..running import application, serves


def test_PRAP_01(bench):
    """Publish the mapped port of a deployed application."""
    _, marker, _ = application(bench, ports_mappings="18101:8080")
    serves(bench, 18101, marker)
