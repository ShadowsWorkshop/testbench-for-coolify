"""Read the same synthetic resources through the MCP server and the REST API."""

import json

from ..bench import check, name
from .test_image_reports import quoted, row_id, sql
from .test_mcp import _start, _tool
from .test_mounts import _mount
from .test_project_config import _application
from .test_query_results import _executions, _tasks
from .test_schedules import _backup
from .test_status import _app, _location
from .test_variables_scope import _shared


def _typed(value):
    kind = {bool: "boolean", int: "number", float: "number", str: "string", type(None): "null",
            list: "array", dict: "object"}[type(value)]
    return f"{json.dumps(value)} ({kind})"


def _expect_field(row, path, field, expected, source="expected"):
    check(field in row, f"{path}.{field} missing")
    actual = row[field]
    check(type(actual) is type(expected) and actual == expected,
          f"{path}.{field}={_typed(actual)}, {source}={_typed(expected)}")


def _included(data, collection, field):
    check(field in data, f"data.{field} missing")
    flag = data[field]
    check(type(flag) is bool, f"data.{field}={_typed(flag)}, expected boolean")
    check(data[collection], f"No data.{collection} rows")
    for i, row in enumerate(data[collection]):
        _expect_field(row, f"data.{collection}[{i}]", field, flag, "data." + field)


def _page(bench, tool, args, number, size, total):
    payload = _tool(bench, tool, args | dict(page=number, per_page=size))
    info = payload["_pagination"]
    check((info["page"], info["per_page"], info["total"], info["total_pages"]) ==
          (number, size, total, (total + size - 1) // size), f"{tool} page {number} has wrong totals")
    return payload["data"]


def _postgres(bench, where):
    return bench.api("POST", "databases/postgresql", 201, where | {"image": "postgres:15.15-alpine"})["uuid"]


def _runs(bench, schedule, sizes):
    bench.step = "Save backup execution sizes as decimal text at one UTC instant"
    owner = row_id("scheduled_database_backups", schedule.split("/")[-1])
    stamp = quoted("2026-10-25 01:30:00")
    ids = [name() for _ in sizes]
    rows = []
    for uuid, size in zip(ids, sizes, strict=True):
        value = "NULL" if size is None else quoted(size)
        rows.append(f"({quoted(uuid)},{owner},'success',{value},{stamp},{stamp},{stamp})")
    sql("""INSERT INTO scheduled_database_backup_executions
        (uuid,scheduled_database_backup_id,status,size,created_at,updated_at,finished_at) VALUES """ + ",".join(rows))
    return ids


def test_PRSX_47(bench):
    """Page previews in numeric order and preserve JSON port overrides, NULL and three fork states."""
    _start(bench)
    _, route, _ = _application(bench)
    app = route.split("/")[-1]
    parent = row_id("applications", app)
    stamp = quoted("2026-12-31 23:59:59")
    bench.step = "Seed three preview rows and a deleted preview"
    for pr, fork, overrides in ((2, "FALSE", {}), (90, "TRUE", {"web": 8081}), (10, "NULL", None), (99, "TRUE", {})):
        value = "NULL" if overrides is None else quoted(json.dumps(overrides))
        gone = stamp if pr == 99 else "NULL"
        sql(f"""INSERT INTO application_previews
            (uuid,application_id,pull_request_id,pull_request_html_url,last_online_at,is_fork_pull_request,
             domain_port_overrides,created_at,updated_at,deleted_at)
            VALUES ({quoted(name())},{parent},{pr},'0',{stamp},{fork},{value},{stamp},{stamp},{gone})""")
    for page, expected in ((1, [90, 10]), (2, [2]), (3, [])):
        bench.step = "Compare REST preview order, count and JSON values"
        reply = bench.http.get(route + "/previews", params=dict(per_page=2, page=page))
        check(reply.status_code == 200 and reply.headers.get("X-Total-Count") == "3", "Wrong preview HTTP or total")
        rows = reply.json()
        check([r["pull_request_id"] for r in rows] == expected, "Wrong REST preview page")
        for r in rows:
            pr = r["pull_request_id"]
            check(r["domain_port_overrides"] == {90: {"web": 8081}, 10: None, 2: []}[pr], "Changed JSON overrides")
            check(r["is_fork_pull_request"] is {90: True, 10: None, 2: False}[pr], "Changed fork flag")
            check(r["pull_request_html_url"] is None, "A zero link should be null")
        data = _page(bench, "list_application_previews", {"uuid": app}, page, 2, 3)
        check([r["uuid"] for r in data["previews"]] == [r["uuid"] for r in rows], "MCP preview order differs")
        check(all(r["last_online_at"] == "2026-12-31 23:59:59" for r in data["previews"]), "Changed preview time")


def test_PRSX_48(bench):
    """List shared variable keys by environment name and UUID without mixing in project keys."""
    _start(bench)
    project, _, env = _application(bench)
    parent = "projects/" + project
    path = parent + "/environments/" + env
    _shared(bench, parent, "SX_SHARED", "parent")
    _shared(bench, path, "SX_ZED", "z", is_literal=True)
    _shared(bench, path, "SX_SHARED", "a", is_multiline=True)
    for selector in (env, "production"):
        args = dict(scope="environment", uuid=selector, project_uuid=project)
        data = _tool(bench, "list_shared_env_keys", args)["data"]
        check(data["uuid"] == env, "The environment name selected another environment")
        keys = data["keys"]
        check([r["key"] for r in keys] == ["SX_SHARED", "SX_ZED"], "Wrong shared variable scope or key order")
        for i, row in enumerate(keys):
            _expect_field(row, f"data.keys[{i}]", "is_literal", i == 1)
            _expect_field(row, f"data.keys[{i}]", "is_multiline", i == 0)
            _expect_field(row, f"data.keys[{i}]", "is_shown_once", False)


def test_PRSX_49(bench):
    """Read two scheduled tasks across a year boundary with opposite shell flags and numeric timeouts."""
    _start(bench)
    path, _, ids = _tasks(bench)
    bench.step = "Put two tasks one second apart at midnight"
    for key, stamp, shell in (("alpha", "2026-12-31 23:59:59", "TRUE"), ("zulu", "2027-01-01 00:00:00", "FALSE")):
        sql(f"UPDATE scheduled_tasks SET created_at={quoted(stamp)}, use_shell={shell} WHERE uuid={quoted(ids[key])}")
    args = dict(resource="application", uuid=path.split("/")[1])
    data = _tool(bench, "list_scheduled_tasks", args)["data"]
    rows = data["tasks"]
    check([r["uuid"] for r in rows] == [ids["zulu"], ids["alpha"]], "Tasks are not in creation order")
    for i, row in enumerate(rows):
        _expect_field(row, f"data.tasks[{i}]", "enabled", False)
        _expect_field(row, f"data.tasks[{i}]", "use_shell", i == 1)
        _expect_field(row, f"data.tasks[{i}]", "timeout", 111)


def test_PRSX_50(bench):
    """Read three pages of tied executions for one task and ignore a second task on the application."""
    _start(bench)
    path, _, ids = _tasks(bench)
    uuids, _ = _executions(bench, ids, [0, -1, 0, 0, 0])
    args = dict(resource="application", uuid=path.split("/")[1], task_uuid=ids["alpha"])
    for page, indices in ((1, [4, 3]), (2, [2, 0]), (3, [1])):
        data = _page(bench, "list_scheduled_task_executions", args, page, 2, 5)
        rows = data["executions"]
        check([r["uuid"] for r in rows] == [uuids[i] for i in indices], f"Wrong task page {page}")
        _included(data, "executions", "message_included")
        for i, row in enumerate(rows):
            _expect_field(row, f"data.executions[{i}]", "status", "success")


def test_PRSX_51(bench):
    """Read text backup sizes as exact integers and preserve NULL across two pages of tied runs."""
    _start(bench)
    db = _postgres(bench, _location(bench))
    schedule = _backup(bench, "databases/" + db, enabled=False)
    sizes = ["0009", None, "0", "9007199254740993"]
    ids = _runs(bench, schedule, sizes)
    args = dict(database_uuid=db, scheduled_backup_uuid=schedule.split("/")[-1])
    for page, indices in ((1, [3, 2]), (2, [1, 0])):
        rows = _page(bench, "list_backup_executions", args, page, 2, 4)["executions"]
        check([r["uuid"] for r in rows] == [ids[i] for i in indices], f"Wrong backup order on page {page}")
        for row, i in zip(rows, indices, strict=True):
            actual = row["size"]
            if sizes[i] is None:
                check(actual is None, "Missing backup size became a number")
            else:
                check(type(actual) is int and actual == int(sizes[i]), "Backup size lost digits or its integer type")


def test_PRSX_52(bench):
    """Filter servers by a true, false or absent reachability flag and compare the selected destination."""
    _start(bench)
    server = bench.server
    for args, present in (({}, True), ({"reachable": "true"}, True), ({"reachable": "false"}, False)):
        payload = _tool(bench, "list_servers", args)
        rows = [r for r in payload["data"] if r["uuid"] == server]
        check(len(rows) == int(present), "The reachability filter selected the wrong server")
        if present:
            check(rows[0]["is_reachable"] is True and rows[0]["is_usable"] is True, "Wrong reachability types")
    expected = bench.api("GET", "servers/" + server + "/destinations")
    rows = _tool(bench, "list_destinations", {"server_uuid": server})["data"]
    check([r["uuid"] for r in rows] == [r["uuid"] for r in expected], "Wrong destination IDs or order")


def _compare_lists(bench, resource, where, uuids):
    args = {k: where[k] for k in ("project_uuid", "server_uuid", "environment_uuid")}
    args.update(name="mIx", status="ExItEd")
    for page, expected in ((1, uuids[:1]), (2, uuids[1:]), (3, [])):
        bench.step = "Compare combined list filters and single-row pages"
        reply = bench.http.get(resource, params=args | dict(page=page, per_page=1))
        check(reply.status_code == 200 and reply.headers.get("X-Total-Count") == "2", "Wrong list HTTP or count")
        check([r["uuid"] for r in reply.json()] == expected, f"Wrong REST {resource} page {page}")
        rows = _page(bench, "list_" + resource, args, page, 1, 2)
        check([r["uuid"] for r in rows] == expected, f"Wrong MCP {resource} page {page}")


def test_PRSX_53(bench):
    """Combine name, status, server, environment and project filters for application pages in REST and MCP."""
    _start(bench)
    where = _location(bench)
    ids = [_app(bench, where | {"name": title}).split("/")[-1] for title in ("z-mix", "a-mix", "other")]
    _app(bench, _location(bench) | {"name": "b-mix"})
    _compare_lists(bench, "applications", where, [ids[1], ids[0]])


def test_PRSX_54(bench):
    """Page one PostgreSQL and one Redis row in name order after applying all five database filters."""
    _start(bench)
    where = _location(bench)
    pg = _postgres(bench, where | {"name": "z-mix"})
    _postgres(bench, where | {"name": "other"})
    redis = bench.api("POST", "databases/redis", 201, where | dict(name="a-mix", image="redis:7.4.7-alpine"))["uuid"]
    _compare_lists(bench, "databases", where, [redis, pg])


def test_PRSX_67(bench):
    """Distinguish null on a persistent volume from the true and false directory flags on file mounts."""
    _start(bench)
    _, route, _ = _application(bench)
    app = route.split("/")[-1]
    bench.step = "Save a volume, a directory and an ordinary file"
    volume = bench.api("POST", route + "/storages", 201,
                       dict(type="persistent", name=name(), mount_path="/sx-data"))["uuid"]
    directory = _mount(bench, app, "/sx-dir", fs_path="./sx-dir", is_directory=True)
    file = _mount(bench, app, "/sx.txt", content="sample")
    data = _tool(bench, "list_storages", dict(resource="application", uuid=app))["data"]
    volumes, files = data["persistent_storages"], data["file_storages"]
    check([r["uuid"] for r in volumes] == [volume], "Wrong persistent volume")
    check([r["uuid"] for r in files] == [directory, file], "Wrong file mounts or order")
    _expect_field(volumes[0], "data.persistent_storages[0]", "is_directory", None)
    for i, row in enumerate(files):
        _expect_field(row, f"data.file_storages[{i}]", "is_directory", i == 0)


def test_PRSX_68(bench):
    """Return each task command flag as the same JSON boolean as the list flag."""
    _start(bench)
    path, _, ids = _tasks(bench)
    args = dict(resource="application", uuid=path.split("/")[1])
    data = _tool(bench, "list_scheduled_tasks", args)["data"]
    check(sorted(r["uuid"] for r in data["tasks"]) == sorted(ids.values()), "Wrong task selection")
    _included(data, "tasks", "command_included")


def test_PRSX_69(bench):
    """Return each database backup message flag as the same JSON boolean as the list flag."""
    _start(bench)
    db = _postgres(bench, _location(bench))
    schedule = _backup(bench, "databases/" + db, enabled=False)
    ids = _runs(bench, schedule, ["17", "23"])
    args = dict(database_uuid=db, scheduled_backup_uuid=schedule.split("/")[-1])
    data = _page(bench, "list_backup_executions", args, 1, 2, 2)
    check([r["uuid"] for r in data["executions"]] == ids[::-1], "Wrong backup execution selection")
    _included(data, "executions", "message_included")
