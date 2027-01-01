"""Compare the expected matrix with the artifacts, including unsuccessful jobs."""
import json
import os
from pathlib import Path

import sqlite_errors
from hunt import HUNTS, TRIALS, sequence
from known import reported
from plan import CASES, GENERATED, PHP_VERSION

GROUP = {case: group for group, cases in CASES.items() for case in cases}
GROUP.update({case: "hunt / " + domain for case, (domain, _) in GENERATED.items()})

DESCRIPTIONS = {
    **{case: title for case, (_, title) in GENERATED.items()},
    "CORE-01": "Sign in, reload the team and sign out",
    "CORE-02": "Create, rename and delete a project across dashboard and API",
    "CORE-03": "Find, rename and remove staging by name and UUID",
    "CORE-04": "Reject incomplete project forms and API requests",
    "CORE-05": "Refuse anonymous access and writes with read-only permissions",
    "UI-01": "Search, sort and page through projects in grid and table views",
    "UI-07": "Switch deployment history and match the active row, URL and logs after reload",
    "UI-08": "Reset and save project edits on desktop and mobile",
    "DEP-01": "Check deployment logs and the HTTP response from the app",
    "DEP-02": "Keep an edited variable through redeploy and restart",
    "DEP-03": "Show the build error and deploy the repaired Dockerfile",
    "DEP-04": "Cancel an active deployment, keep the live app and deploy again",
    "APP-01": "Reject conflicting image versions and parse a full Docker reference",
    "APP-02": "Reach a Compose service through its gateway",
    "APP-05": "Keep the rollback on restart and use the configured tag on fresh start",
    "APP-06": "Cancel a queued release without replacing the live container",
    "APP-08": "Keep project variables separate across redeployments",
    "APP-09": "Record one task execution and one write for each manual trigger",
    "APP-10": "Build a selected Dockerfile stage, then clear it and serve the final stage",
    "APP-11": "Deploy image tag zero and switch to tag one without changing the marker",
    "DB-01": "Keep PostgreSQL data across restart",
    "DB-04": "Keep MySQL data across restart",
    "DB-05": "Keep Redis data across restart",
    "DB-06": "Restore a PostgreSQL backup into a fresh database and compare rows",
    "DB-07": "Restore a MySQL backup into a fresh database and compare rows",
    "SVC-01": "Launch Umami from the dashboard catalog",
    "SVC-02": "Retain Umami data on restart",
    "GO-01": "Pause a worker and run its queued task once on resume",
    "GO-02": "Resize a worker pool and retry a failed task",
    "GO-03": "Preserve Unicode project data and search after restart",
    "GO-04": "Save concurrent project edits during deployment",
    "GO-05": "Restore the SQLite snapshot and deploy again",
    "GO-06": "Reject a corrupt SQLite snapshot and retain live data",
    "GO-07": "Prefer an environment UUID over an identical name",
    "INF-03": "Preserve a file across container replacement",
    "FZ-01": "Round-trip Unicode, whitespace and partial project edits",
    "FZ-02": "Reject invalid lengths without saving any fields",
    "FZ-03": "Keep both simultaneous edits to the same project",
    "FZ-04": "Match environment state after each add, rename and delete",
    "FZ-05": "Reject duplicate names and reuse deleted names across projects",
    "FZ-06": "Preserve literal values from API to running container",
    "FZ-07": "Rename and search for multilingual projects on mobile and desktop",
    "FZ-08": "Keep the live release after a bad tag and deploy the correction",
    "FZ-09": "Preserve health check settings across partial edits and invalid updates",
    "FZ-10": "Apply changed CPU and memory limits to the replacement container",
    "FZ-11": "Read back generated application settings and their types",
    "FZ-12": "Clear text and preserve explicit zero and false values",
    "FZ-13": "Keep concurrent application edits from two clients",
    "FZ-14": "Reject a stale edit after application deletion",
    "FZ-15": "Preserve unrelated settings on repeated partial saves",
    "FZ-16": "Keep database settings intact after an invalid change",
    "FZ-17": "Normalize, deduplicate and detach Unicode tags",
}


def hunt_evidence(folder, case, scripts, passed):
    actual = json.loads((folder / f"{case}.json").read_text())
    seen = json.loads((folder / f"{case}-observed.json").read_text())
    if actual != scripts or not isinstance(seen, list) or len(seen) > TRIALS:
        raise ValueError("Unexpected hunt inputs or trials")
    if passed and len(seen) != TRIALS:
        raise ValueError("Missing trials")
    for steps, events in zip(scripts, seen):
        actions = [step["action"] for step in steps]
        if [event["action"] for event in events] != actions[:len(events)]:
            raise ValueError("Unexpected action sequence")
        if passed and (len(events) != len(steps) or any("status" not in event for event in events)):
            raise ValueError("Missing observations")
    return seen


def short_error(detail):
    # Keep the error at the end of a long step description.
    return detail if len(detail) <= 160 else "..." + detail[-157:]


def evaluate(matrix, shards, digest):
    complete = True
    passed = True
    rows = {}
    traces = {}
    notes = []
    counts = {"passed": 0, "failed": 0, "blocked": 0, "known": 0}
    failures = {}
    known = {}
    fixed = {}
    blocked = []
    issues = []
    observations = {}
    bulk_results = []
    differences = []
    attempted = 0
    planned = 0
    expected = set()
    for job in matrix["include"]:
        db, cluster = job["database"], job["cluster"]
        profile = "php" if cluster == "php" else db
        label = f"{cluster}-{job['shard']}" if "shard" in job else cluster
        folder = shards / f"results-{db}-{label}"
        expected.add(folder.name)
        # A single downloaded artifact can be unpacked directly into the target.
        if len(matrix["include"]) == 1 and not folder.exists() and (shards / "job.json").is_file():
            folder = shards
        cases = job["cases"]
        problem = "missing or unreadable job.json"
        try:
            meta = json.loads((folder / "job.json").read_text())
            problem = "invalid job identity or timing"
            image = job["php_digest"] if cluster == "php" else digest
            if (meta["database"], meta["cluster"], meta["digest"]) != (db, cluster, image):
                raise ValueError("Shard identity mismatch")
            notes.append(f"- {db} / {label} took {int(meta['elapsed'])}s")
            problem = "missing or unreadable cases.json"
            records = json.loads((folder / "cases.json").read_text())
            problem = "duplicate or unexpected case IDs"
            by_id = {r["id"]: r for r in records}
            if len(by_id) != len(records) or not by_id.keys() <= set(cases):
                raise ValueError(problem)
        except (OSError, KeyError, ValueError, TypeError):
            issues.append(f"{db}/{label} {problem}")
            by_id = {}
        for case in cases:
            try:
                record = by_id[case]
                if record["status"] not in counts or (record["status"] == "known" and not record.get("issue")):
                    raise ValueError("Bad result")
                float(record["seconds"])
            except (KeyError, ValueError, TypeError):
                record = dict(status="blocked", seconds=0, detail="Missing or invalid results")
            if case.startswith("FZ-") and record["status"] == "passed":
                try:
                    trace = (folder / f"{case}.jsonl").read_bytes()
                except OSError:
                    trace = b""
                if not trace or traces.setdefault(case, trace) != trace:
                    issues.append(f"{case} has empty or different inputs across profiles")
                    complete = passed = False
            status = record["status"]
            if case in HUNTS:
                scripts = [sequence(os.environ["FUZZ_SEED"], case, i) for i in range(TRIALS)]
                planned += sum(map(len, scripts))
                if status != "blocked":
                    try:
                        seen = hunt_evidence(folder, case, scripts, status == "passed")
                        attempted += sum(map(len, seen))
                        if status == "passed":
                            if case == "H-57":
                                saved = [trial[0].get("first_saved") for trial in seen]
                                if not all(type(flag) is bool for flag in saved):
                                    raise ValueError("Missing bulk edit observations")
                                bulk_results.append(f"{profile} {sum(saved)}/{len(saved)}")
                            other, reference = observations.setdefault(case, (profile, seen))
                            if reference != seen:
                                i = next(i for i in range(TRIALS) if seen[i] != reference[i])
                                j = next(j for j, event in enumerate(seen[i]) if event != reference[i][j])
                                differences.append(f"DIFF {case} {other} vs {profile} at trial {i+1}, step {j+1}")
                                passed = False
                    except (OSError, ValueError, TypeError, KeyError):
                        issues.append(f"{case} {db}/{label} missing or inconsistent hunt evidence")
                        complete = passed = False
                if status == "failed":
                    notes.append(f"- {case} · Check `{folder.name}/{case}-issue.md` for reproduction details.")
            counts[status] += 1
            complete &= status != "blocked"
            passed &= status in ("passed", "known")
            if status == "passed" and reported(case, profile):
                fixed.setdefault((case, reported(case, profile)), []).append(profile)
            rows.setdefault(case, {})[profile] = (status, float(record["seconds"]))
            if status != "passed":
                detail = " ".join(str(record.get("detail") or "No details recorded").split())
                notes.append(f"- **{profile} / {case}** {detail}")
                target = f"{db}/{label}"
                if status == "known":
                    known.setdefault((case, record["issue"]), []).append(profile)
                elif status == "failed":
                    failures.setdefault((case, detail), []).append(profile if case in GENERATED else target)
                else:
                    blocked.append(f"BLOCKED {case} {target}: {short_error(detail)}")
    if any(p.name not in expected for p in shards.glob("results-*")):
        issues.append("Unexpected shard artifact")
        complete = passed = False
    notes.extend(f"- {issue}" for issue in issues)
    labels = {"postgres": "Go / PostgreSQL", "sqlite": "Go / SQLite", "php": f"PHP {PHP_VERSION} / PostgreSQL"}
    columns = [key for key in labels if any(key in states for states in rows.values())]
    header = " | ".join(labels[key] for key in columns)
    lines = [f"| Cluster | Case | What we check | {header} |", "| " + "--- | " * (3 + len(columns))]
    for case, states in rows.items():
        cells = " | ".join(f"{states[key][0]} ({states[key][1]:.1f}s)" if key in states else "—"
                           for key in columns)
        lines.append(f"| {GROUP[case]} | {case} | {DESCRIPTIONS[case]} | {cells} |")
        if {"passed", "failed"} <= {status for status, _ in states.values()}:
            comparison = ", ".join(f"{labels[key]} {states[key][0]}" for key in columns if key in states)
            differences.append(f"DIFF {case}: {comparison}")
    # Put counts and failed assertions first in the watcher's limited log excerpt.
    totals = ", ".join(f"{count} {status}" for status, count in counts.items()
                       if count or status != "known")
    summary = [totals]
    if planned:
        stats = f"Hunt seed {os.environ['FUZZ_SEED']} · {attempted}/{planned} generated actions attempted"
        summary.append(stats)
        notes.insert(0, stats)
    if bulk_results:
        detail = "H-57 first edit persisted after batch rejection · " + ", ".join(bulk_results)
        summary.append(detail)
        notes.insert(1, detail)
    if planned and failures:
        if "postgres" in columns or "sqlite" in columns:
            summary.append(f"Go {digest}")
        if "php" in columns:
            summary.append(f"PHP {PHP_VERSION} / PostgreSQL")
    # Group exact matches before shortening the error for the watcher.
    for (case, detail), targets in failures.items():
        if case in HUNTS:
            detail = detail.removeprefix(f"call / {DESCRIPTIONS[case]} ")
        summary.append(f"FAILED {case} {', '.join(targets)}: {short_error(detail)}")
    summary.extend(differences)
    summary.extend(f"FIXED {case} {', '.join(targets)}: passes now, verify {issue} and update ci/known.py"
                   for (case, issue), targets in fixed.items())
    summary.extend(f"KNOWN {case} {', '.join(targets)}: {issue}" for (case, issue), targets in known.items())
    summary.extend(f"INCOMPLETE {issue}" for issue in issues)
    summary.extend(blocked)
    highlights = [f"- {line}" for line in summary if line.startswith(("DIFF", "FIXED", "KNOWN"))]
    return complete, passed, "\n".join(highlights + [""] + lines + [""] + notes), summary


def main():
    digest = os.environ["DIGEST"]
    matrix = json.loads(os.environ["MATRIX"])
    complete, passed, table, summary = evaluate(matrix, Path("shards"), digest)
    refused = sqlite_errors.merge([(path.parent.name.removeprefix("results-sqlite-"), json.loads(path.read_text()))
                                   for path in sorted(Path("shards").rglob("sqlite.json"))])
    for line in summary + refused:
        print(f"SUMMARY: {line}")
    outcome = "Passed" if passed else "Failed" if complete else "Incomplete"
    run = os.environ["GITHUB_RUN_ID"]
    url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run}"
    revision = os.environ["GITHUB_SHA"]
    replay = ""
    images = {}
    for job in matrix["include"]:
        if job["cluster"] == "php":
            images[f"PHP {PHP_VERSION}"] = job["php_digest"]
        else:
            images["Go"] = digest
    refs = "".join(f"{name} image `{value}`  \n" for name, value in images.items())
    if any(case in HUNTS for job in matrix["include"] for case in job["cases"]):
        replay = (f"Hunt seed `{os.environ['FUZZ_SEED']}`. Use `hunt` and the case ID to replay across profiles. "
                  "The matching artifact contains generated inputs, observations and issue drafts for failed checks.\n\n")
    elif any(case.startswith("FZ-") for job in matrix["include"] for case in job["cases"]):
        suite = "full" if os.environ["FUZZ_ROUNDS"] == "4" else "standard"
        replay = (f"Replay with suite `{suite}`, fuzz seed "
                  f"`{os.environ['FUZZ_SEED']}` and the case ID. "
                  "Use the recorded Go digest or select the PHP cluster for PHP. "
                  "Each shard artifact contains the generated inputs, one JSON line per step.\n\n")
    Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(
        f"## Coolify · {outcome}\n\n{refs}Testbench `{revision}`\n\n"
        f"{replay}{table}\n\n[Jobs and diagnostics]({url})\n"
    )
    if complete:
        Path("checked.json").write_text(json.dumps(dict(digest=digest, revision=revision,
                                                         run=run, outcome=outcome)))
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("complete=true", "hash=" + digest.split(":")[1], sep="\n", file=output)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
