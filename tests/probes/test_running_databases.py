from ..bench import check
from ..running import database

POSTGRES = "postgres:15.15-alpine"


def test_PRDB_01(bench):
    """Apply the memory limit of a started database."""
    _, container = database(bench, "postgresql", POSTGRES, limits_memory="256M")
    check(container["HostConfig"]["Memory"] == 256 * 1024 ** 2, "The container does not have the memory limit")
