from ..bench import name
from ..running import IMAGE, serves, service


def test_PRSV_01(bench):
    """Publish the mapped port of a started service."""
    marker = name()
    service(bench, f"""services:
  web:
    image: {IMAGE}
    environment:
      TEST_MARKER: {marker}
    ports:
      - "18301:8080"
""", "web")
    serves(bench, 18301, marker)
