"""Read exact row identities through the API. Only disposable history data comes from SQL."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from ..bench import check, name
from .test_image_reports import quoted, sql
from .test_project_config import _application
from .test_variables_scope import _key, _shared


def _events(bench, words, dates=None):
    bench.step = "Seed distinct events in input order"
    prefix = name() + "-"
    values = []
    for i, word in enumerate(words):
        date = dates[i] if dates else "2026-12-01 01:00:00"
        metadata = json.dumps(dict(items=[dict(id=9007199254740993 + i, live=False), None],
                                   labels=["Ä", "🦦"], code="0007"))
        values.append(f"(0,'fixture.match','api','updated','user',{quoted(prefix + word)},"
                      f"{quoted(metadata)},'{date}')")
    sql("""INSERT INTO audit_events (team_id,event,source,action,actor_type,description,metadata,created_at)
        VALUES """ + ",".join(values))
    return prefix


def _read(bench, prefix, pattern="", page=1, size=25):
    reply = bench.http.get("audit-events", params=dict(source="api", action="updated", search=prefix + pattern,
                                                       page=page, per_page=size))
    check(reply.status_code == 200, f"Event search HTTP {reply.status_code}")
    return reply.json(), reply.headers.get("X-Total-Count")


def _match(bench, prefix, pattern, expected, label):
    bench.step = "Compare " + label + " search rows, count and order"
    rows, total = _read(bench, prefix, pattern)
    check(total == str(len(expected)), f"{label} expected {len(expected)} matches, got {len(rows)}")
    check([r["description"] for r in rows] == [prefix + word for word in expected], f"Wrong rows for {label}")


def test_PRSX_25(bench):
    """Distinguish literal percent, underscore and backslash from LIKE patterns."""
    words = ["a%b", "a_b", "a\\b", "ab", "aXXb", "a🦦b"]
    prefix = _events(bench, words)
    _match(bench, prefix, r"a\%b", [words[0]], "escaped percent")
    _match(bench, prefix, r"a\_b", [words[1]], "escaped underscore")
    _match(bench, prefix, r"a\\b", [words[2]], "escaped backslash")
    _match(bench, prefix, "a_b", [words[i] for i in (5, 2, 1, 0)], "one character")
    _match(bench, prefix, "a%b", words[::-1], "zero or more characters")


def test_PRSX_26(bench):
    """Keep distinct Unicode case, combining marks and emoji in case-sensitive searches."""
    words = ["März", "MÄRZ", "Ma\u0308rz", "märz", "m🦦rz", "m🦦🦦rz"]
    prefix = _events(bench, words)
    for word in words[:4]:
        _match(bench, prefix, word, [word], "case and combining marks")
    _match(bench, prefix, "m_rz", [words[4], words[3]], "one Unicode character")


def test_PRSX_27(bench):
    """Preserve integers above two to the power 53, numeric text, NULL and booleans inside JSON arrays."""
    prefix = _events(bench, ["one", "two"])
    bench.step = "Read nested audit metadata without floating point conversion"
    rows, total = _read(bench, prefix)
    check(total == "2" and len(rows) == 2, "Wrong number of metadata rows")
    for row, expected in zip(rows, [9007199254740994, 9007199254740993], strict=True):
        data = row.get("metadata") or {}
        check(data.get("labels") == ["Ä", "🦦"] and data.get("code") == "0007", "JSON strings changed")
        items = data.get("items", [])
        check(len(items) == 2 and items[1] is None and items[0]["live"] is False, "JSON array shape changed")
        actual = items[0]["id"]
        check(type(actual) is int and actual == expected, f"Lost precision in JSON integer at offset {expected-9007199254740993}")


def test_PRSX_28(bench):
    """Page events across leap day and the month boundary without losing microseconds or ties."""
    dates = ["2024-03-01 00:00:00.000000", "2024-02-29 23:59:59.999999",
             "2024-02-29 23:59:59.999998", "2024-03-01 00:00:00.000000"]
    prefix = _events(bench, ["first", "last", "before", "second"], dates)
    bench.step = "Compare UTC month boundary, page cut and tie order"
    for page, indices in ((1, [3, 0]), (2, [1, 2])):
        rows, total = _read(bench, prefix, page=page, size=2)
        check(total == "4" and len(rows) == 2, "Wrong leap-day page size or count")
        expected = [dates[i].replace(" ", "T") + "Z" for i in indices]
        check([r["created_at"] for r in rows] == expected, f"Changed UTC microseconds on page {page}")
        check(rows[0]["description"] == prefix + ("second" if page == 1 else "last"), "Wrong date tie order")


def _parallel(bench, operations):
    gate = Barrier(2)

    def send(operation):
        gate.wait(timeout=10)
        path, data = operation
        return bench.http.patch(path, json=data).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(send, operations))


def test_PRSX_29(bench):
    """Keep both parallel writes to separate application variables, then delete just one."""
    _, route, _ = _application(bench)
    path = route + "/envs/bulk"
    keys = [_key(), _key()]
    data = [dict(key=k, value="first", is_runtime=True, is_buildtime=False) for k in keys]
    bench.api("PATCH", path, 201, {"data": data})
    bench.step = "Start two bulk changes on the same application at once"
    statuses = _parallel(bench, [(path, {"data": [item | dict(value=f"00{i}")]}) for i, item in enumerate(data, 1)])
    check(statuses == [201, 201], f"Parallel bulk HTTP {statuses}")

    def read():
        return [v for v in bench.api("GET", route + "/envs") if v["key"] in keys and v["is_preview"] is False]

    rows = read()
    check([(v["key"], v["value"]) for v in rows] == list(zip(keys, ["001", "002"])), "Lost or reordered bulk write")
    bench.step = "Remove one variable and check the other row"
    bench.api("DELETE", route + "/envs/" + rows[0]["uuid"])
    check([v["uuid"] for v in read()] == [rows[1]["uuid"]], "Delete affected another variable")


def test_PRSX_30(bench):
    """Change two shared variables at once by ID and preserve the key and scope of each."""
    project, _, env = _application(bench)
    scope = f"projects/{project}/environments/{env}"
    keys = [_key(), _key()]
    paths = [_shared(bench, scope, key, "before") for key in keys]
    bench.step = "Update two shared variable models in parallel"
    statuses = _parallel(bench, [(p, dict(value=v)) for p, v in zip(paths, ["west", "east"])])
    check(statuses == [200, 200], f"Parallel model HTTP {statuses}")
    rows = [r for r in bench.api("GET", scope + "/envs") if r["key"] in keys]
    check([(r["key"], r["value"]) for r in rows] == list(zip(keys, ["west", "east"])), "Lost shared value or order")
    bench.api("DELETE", paths[0])
    rows = [r["key"] for r in bench.api("GET", scope + "/envs") if r["key"] in keys]
    check(rows == keys[1:], "A shared delete affected the second row")
