"""Delete a Compose service between the start of its build and container creation.

PHP v4.8.0-rc.2, under app/
* Actions/Service/StartService.php:64-66,87,100 starts one remote script.
  Actions/CoolifyTask/RunRemoteProcess.php:117-126 waits for its exit.
* Http/Controllers/Api/ServicesController.php:1123-1132 hides the service
  before Jobs/DeleteResourceJob.php:91-98 runs the two removal passes.
* Actions/Service/StopService.php:24-33 cancels the activity in the database,
  then :53-55,104-112 stops and removes containers by name.
* Actions/Service/DeleteService.php:21-32,126-137 gets the last list of
  container IDs. A container that Compose creates AFTER this lookup can
  survive. Jobs/DeleteResourceJob.php:137,154-159 and DeleteService.php:153
  then remove the service record. There is no check after Compose exits.

Go origin/laravel-go, under backend/internal/
* jobs/deploysvc/start.go:132-134,142-156, activity/run.go:71,108-123,
  stopping/stopping.go:259-263,298-306, jobs/misc/delete_resource.go:162,
  196-199,364-376,404-417 have the same order.

The service network is external (PHP bootstrap/helpers/shared.php:3504-3507,
Go compose/parser.go:151). Its removal can prevent Compose from starting
the container. Test full removal and PRCR-16's explicit keep choices
separately. Each has a control with the start already complete.
"""

from datetime import datetime
import re
import signal
import subprocess
import time

import httpx

from ..bench import CheckFailed, check, name
from ..running import inspect
from .test_leftovers import _networks, _volumes
from .test_running_backups import _host_output
from .test_service_databases import _sql
from .test_service_edits import _stopped
from .test_status import NGINX


def _compose(revision, control):
    # Each RUN contains a different revision so BuildKit cannot reuse it.
    # The complete progress words occur only in printf output, never in
    # the Dockerfile printed by the builder. Both log writers throttle at 200 ms.
    steps = "" if control else (
        r"sleep 1 && printf 'packing-%s\n' early && sleep 4 && "
        r"printf 'packing-%s\n' late && sleep 2 && printf 'packing-%s\n' done && "
    )
    return f"""services:
  web:
    build:
      context: .
      dockerfile_inline: |
        FROM {NGINX}
        RUN {steps}echo {revision} > /usr/share/nginx/html/index.html
        LABEL revision={revision}
    volumes:
      - uploads:/probe
volumes:
  uploads: {{}}
"""


def _progress(uuid, activity):
    # GET activity becomes unavailable as soon as DELETE is accepted.
    # Only read fixed categories from this start. A cancelled status by
    # itself does not mean that the remote command has exited.
    result = _sql(f"""SELECT
        CASE WHEN description LIKE '%packing-done%' THEN 'done'
             WHEN description LIKE '%packing-late%' THEN 'late'
             WHEN description LIKE '%packing-early%' THEN 'early' ELSE 'waiting' END,
        CASE WHEN (properties->>'exitCode') IS NULL THEN 'pending'
             WHEN CAST(properties->>'exitCode' AS TEXT)='0' THEN 'ok' ELSE 'error' END,
        CASE WHEN EXISTS (SELECT 1 FROM services WHERE uuid='{uuid}') THEN 0 ELSE 1 END
        FROM activity_log WHERE id={activity} AND properties->>'type_uuid'='{uuid}'""")
    check(result, "The service start activity is missing")
    phase, exit_state, gone = result.split("|")
    return phase, exit_state, gone == "1"


def _ready(uuid, activity, delay):
    target = "early" if delay == 0 else "late"
    end = time.monotonic() + 22
    while time.monotonic() < end:
        phase, result, _ = _progress(uuid, activity)
        if delay is None and result == "ok":
            return
        if delay is not None and phase == target and result == "pending":
            return
        check(result == "pending" and phase != "done",
              f"Start reached {phase} with command {result} before the requested delete point")
        time.sleep(0.2)
    raise CheckFailed("The service start did not reach the requested delete point")


def _state(uuid, revision):
    row = inspect("web-" + uuid)
    state, created = "absent", None
    if row:
        check(row["Config"]["Labels"].get("revision") == revision, "Docker found a different build")
        state = row["State"]["Status"]
        if state not in ("created", "running", "restarting", "removing", "paused", "exited", "dead"):
            state = "other"
        created = datetime.fromisoformat(row["Created"].replace("Z", "+00:00")).timestamp()
    network = uuid in _networks(uuid)
    folder = _host_output("test", "-d", "/data/coolify/services/" + uuid, allow_missing=True) is not None
    return state, created, network, folder, bool(_volumes(uuid))


def _attempt(bench, capsys, keep, delay):
    policy = "keep-network-folder" if keep else "remove-all"
    point = "control" if delay is None else f"delay={delay}s"
    revision = name()
    route = _stopped(bench, _compose(revision, delay is None))
    uuid = route.split("/")[1]
    check(re.fullmatch(r"[a-zA-Z0-9_-]+", uuid), "Unexpected service identifier")
    bench.step = f"Start the service and wait for the delete point ({policy}, {point})"
    activity = int(bench.api("POST", route + "/start", 200, {})["activity_id"])
    _ready(uuid, activity, delay)
    state, _, network, folder, volume = _state(uuid, revision)
    check(network and folder, "The service network or configuration folder is missing before DELETE")
    if delay is None:
        check(state == "running" and volume, "The control build did not start with its uploads volume")
    else:
        check(state == "absent", f"Before the delete request the container was already {state}")

    bench.step = f"Delete the service and wait for both jobs ({policy}, {point})"
    remove = "false" if keep else "true"
    request = (route + "?delete_volumes=true&docker_cleanup=false"
               f"&delete_connected_networks={remove}&delete_configurations={remove}")
    start = time.monotonic()
    code = bench.http.delete(request).status_code
    check(code == 200 or (delay is not None and code in (409, 422)), f"DELETE returned HTTP {code}")
    removed_at = None
    removal_ms = exit_ms = "pending"
    while True:
        _, result, gone = _progress(uuid, activity)
        elapsed = time.monotonic() - start
        if gone and removed_at is None:
            removed_at = time.time()
            removal_ms = round(elapsed * 1000)
        if result != "pending" and exit_ms == "pending":
            exit_ms = "before-delete" if delay is None else round(elapsed * 1000)
        if result != "pending" and (gone or code != 200):
            break
        if elapsed >= 15:
            break
        time.sleep(0.25)

    # Check after the actual command exit, even if the service disappeared
    # seconds earlier. Never count an immediate API 404 as worker completion.
    http = bench.http.get(route).status_code
    state, created, network, folder, volume = _state(uuid, revision)
    # The row may have gone between polls. Count only proven late creations.
    after = bool(created and removed_at and created > removed_at)
    running = http == 404 and gone and state == "running"
    with capsys.disabled():
        print(f"PRSJ-94 {policy} {point} DELETE={code} GET={http} row-gone={int(gone)} "
              f"row-gone-ms={removal_ms} command-exit-ms={exit_ms} "
              f"command={result} container={state} created-after-observed-removal={int(after)} "
              f"network={int(network)} folder={int(folder)} volume={int(volume)}", flush=True)
    if code != 200:
        check(http == 200 and not gone and state == "running" and result == "ok",
              "The refused deletion did not leave a working service")
        return None
    clean = (http == 404 and gone and result != "pending" and state == "absent"
             and network == keep and folder == keep and not volume)
    return running, after, clean


def test_PRSJ_94(bench, capsys):
    """Keep a deleted service gone when its Compose build finishes."""
    def expired(*_):
        raise CheckFailed("The service deletion check reached its 107 second limit")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.alarm(107)
    try:
        for keep in (False, True):
            _, _, clean = _attempt(bench, capsys, keep, None)
            check(clean, "Deletion after a finished build did not honor the selected cleanup options")

        # Repeat PRCR-16 at each point when time permits. Report every
        # observation before failing so one survivor cannot hide the rest.
        results = {True: [], False: []}
        for keep in (True, False, True):
            for delay in (0, 4):
                if len(results[keep]) >= 2 and signal.getitimer(signal.ITIMER_REAL)[0] < 18:
                    break
                results[keep].append(_attempt(bench, capsys, keep, delay))
        detail = []
        failures = 0
        for keep, attempts in results.items():
            rows = [row for row in attempts if row is not None]
            running = sum(live for live, _, _ in rows)
            later = sum(live and after for live, after, _ in rows)
            failed = sum(not clean for _, _, clean in rows)
            failures += failed
            label = "keep network and folder" if keep else "remove all"
            detail.append(f"{label} {running}/{len(rows)} running after accepted DELETE, "
                          f"{later} created after removal, {failed} cleanup failures, {len(attempts) - len(rows)} refused")
        summary = ", ".join(detail)
        with capsys.disabled():
            print("PRSJ-94 " + summary, flush=True)
        bench.step = "Compare the finished builds with both deletion controls"
        check(failures == 0, summary)
    except (subprocess.SubprocessError, httpx.HTTPError):
        raise CheckFailed("A runner command or API request did not complete") from None
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
