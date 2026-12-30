"""Compare the expected matrix with the artifacts, including unsuccessful jobs."""
import json
import os
from pathlib import Path


def evaluate(matrix, shards, digest):
    complete = True
    passed = True
    rows = {}
    notes = []
    expected = set()
    for job in matrix["include"]:
        db, cluster = job["database"], job["cluster"]
        folder = shards / f"results-{db}-{cluster}"
        expected.add(folder.name)
        cases = job["cases"]
        try:
            meta = json.loads((folder / "job.json").read_text())
            if (meta["database"], meta["cluster"], meta["digest"]) != (db, cluster, digest):
                raise ValueError("Shard identity mismatch")
            notes.append(f"- {db} / {cluster} took {int(meta['elapsed'])}s")
            records = json.loads((folder / "cases.json").read_text())
            if sorted(r["id"] for r in records) != sorted(cases):
                raise ValueError("Missing, duplicate or unexpected IDs")
            for record in records:
                if record["status"] not in ("passed", "failed", "blocked"):
                    raise ValueError("Bad result")
                float(record["seconds"])
        except (OSError, KeyError, ValueError, TypeError):
            notes.append(f"- **{db} / {cluster}** has missing or invalid results")
            records = [dict(id=case, status="blocked", seconds=0) for case in cases]
        for record in records:
            case = record["id"]
            status = record["status"]
            complete &= status != "blocked"
            passed &= status == "passed"
            rows.setdefault((cluster, case), {})[db] = f"{status} ({float(record['seconds']):.1f}s)"
            if record.get("detail"):
                notes.append(f"- **{db} / {case}** {record['detail']}")
    if any(p.name not in expected for p in shards.glob("results-*")):
        notes.append("- Unexpected shard artifact")
        complete = passed = False
    lines = ["| Cluster | Case | PostgreSQL | SQLite |", "| --- | --- | --- | --- |"]
    for (group, case), states in rows.items():
        lines.append(f"| {group} | {case} | {states.get('postgres', '—')} | {states.get('sqlite', '—')} |")
    return complete, passed, "\n".join(lines + [""] + notes)


def main():
    digest = os.environ["DIGEST"]
    complete, passed, table = evaluate(json.loads(os.environ["MATRIX"]), Path("shards"), digest)
    outcome = "Passed" if passed else "Failed" if complete else "Incomplete"
    run = os.environ["GITHUB_RUN_ID"]
    url = f"{os.environ['GITHUB_SERVER_URL']}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run}"
    revision = os.environ["GITHUB_SHA"]
    Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(
        f"## Coolify Go · {outcome}\n\nImage `{digest}`  \nTestbench `{revision}`\n\n"
        f"{table}\n\n[Jobs and diagnostics]({url})\n"
    )
    if complete:
        Path("checked.json").write_text(json.dumps(dict(digest=digest, revision=revision,
                                                         run=run, outcome=outcome)))
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print("complete=true", "hash=" + digest.split(":")[1], sep="\n", file=output)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
