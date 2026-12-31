"""Pin the Go and PHP images and select the Actions matrix."""
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.request import Request, urlopen

from hunt import HUNTS
from images import IMAGE, PHP_VERSION
from probes import PROBES

GENERATED = HUNTS | PROBES

DB_SHARDS = {"mysql": ["DB-04", "DB-07"], "postgres-redis": ["DB-01", "DB-05", "DB-06"]}
CASES = {
    "databases": [case for shard in DB_SHARDS.values() for case in shard],
    "deployment": ["DEP-01", "DEP-02", "DEP-03", "DEP-04"],
    "compose": ["APP-02"],
    "services": ["SVC-01", "SVC-02"],
    "runtime": ["GO-04", "GO-01", "GO-02", "GO-03"],  # Restart Coolify last.
    "applications": ["APP-01", "APP-06", "APP-08", "APP-09", "UI-07"],
    "lifecycle": ["APP-05", "APP-10", "APP-11", "INF-03"],
    "fuzz": ["FZ-01", "FZ-02", "FZ-03", "FZ-04", "FZ-05", "FZ-06", "FZ-07", "FZ-08",
             "FZ-09", "FZ-10", "FZ-11", "FZ-12", "FZ-13", "FZ-14", "FZ-15", "FZ-16", "FZ-17"],
    "core": ["CORE-01", "CORE-02", "CORE-03", "CORE-04", "CORE-05", "UI-01", "UI-08", "GO-07"],
    "recovery": ["GO-06", "GO-05"],  # Check rejection before the actual restore.
}
SMOKE = {"CORE-01", "CORE-02", "DEP-01"}
PHP_CASES = ["CORE-03", "CORE-05", "GO-07", "FZ-01", "FZ-02", "FZ-03", "UI-08", "DEP-01"]
BROWSER = {"CORE-01", "CORE-02", "CORE-04", "UI-01", "UI-07", "UI-08", "APP-01",
           "DEP-01", "DEP-02", "DEP-03", "SVC-01", "GO-01", "GO-03", "INF-03", "FZ-07"}
DIGEST = r"sha256:[a-f0-9]{64}"
SMALL = 5


def select(inputs):
    if not re.fullmatch(r"[0-9]{0,20}", inputs.get("fuzz_seed", "")):
        raise ValueError("Use up to 20 decimal digits for the fuzz seed")
    database = inputs.get("database", "both")
    suite = inputs.get("suite", "standard")
    cluster = inputs.get("cluster", "all")
    # One case, several cases or whole probe shards such as probe-running_parts.
    case = set(re.split(r"[\s,]+", inputs.get("test_id", "").strip().upper())) - {""}
    if database not in ("both", "postgres", "sqlite") or suite not in ("smoke", "standard", "full", "hunt"):
        raise ValueError("Invalid database or suite")
    known = {key for ids in CASES.values() for key in ids} | set(PHP_CASES)
    known |= {name.upper() for key, (kind, _) in GENERATED.items() for name in (key, kind)}
    if case - known:
        raise ValueError("Unknown test ID. Check the test ID and cluster.")
    jobs = []
    for group, ids in CASES.items():
        if cluster not in ("all", group):
            continue
        selected = [i for i in ids if i in case] if case else [
            i for i in ids if suite != "smoke" or i in SMOKE
        ]
        for db in ("postgres", "sqlite"):
            if group == "recovery" and db != "sqlite":
                continue
            if selected and database in ("both", db):
                if group == "databases":
                    for shard, members in DB_SHARDS.items():
                        cases = [key for key in members if key in selected]
                        if cases:
                            jobs.append(dict(database=db, cluster=group, shard=shard,
                                             cases=cases, browser=False))
                else:
                    jobs.append(dict(database=db, cluster=group, cases=selected,
                                     browser=not BROWSER.isdisjoint(selected)))
    # Keep an explicit Go case selection isolated. Use the php cluster for a PHP replay.
    compare = cluster == "all" and not case and suite != "smoke"
    if database != "sqlite" and (cluster == "php" or compare):
        shared = [key for key in PHP_CASES if not case or key in case]
        if shared:
            # Leave short core and recovery jobs for the next available slots.
            jobs.insert(0, dict(database="postgres", cluster="php", cases=shared,
                                browser=not BROWSER.isdisjoint(shared)))
    if cluster in ("all", "hunt", "php") and (case or suite == "hunt" or cluster == "hunt"):
        shards = {}
        for key, (kind, _) in GENERATED.items():
            if not case or case & {key, kind.upper()}:
                shards.setdefault(kind, []).append(key)
        if not case:
            # GitHub allows 256 jobs in one matrix, so the very small probe files share a job in a run of all probes.
            for kind in sorted(shards):
                if kind.startswith("probe-") and not kind.startswith("probe-page") and len(shards[kind]) < SMALL:
                    shards.setdefault("probe-small", []).extend(shards.pop(kind))
        for domain, ids in sorted(shards.items()):
            if cluster != "php":
                for db in ("postgres", "sqlite"):
                    if database in ("both", db):
                        jobs.append(dict(database=db, cluster="hunt", shard=domain, cases=ids,
                                         browser=domain.startswith("probe-page")))
            if database != "sqlite" and (not case or cluster == "php" or cluster == "all"):
                jobs.append(dict(database="postgres", cluster="php", shard=domain, cases=ids,
                                 browser=domain.startswith("probe-page")))
    if not jobs:
        raise ValueError("No matching case. Check the test ID and cluster.")
    return {"include": jobs}


def resolve(tag, *, php=False):
    if php:
        if tag != PHP_VERSION:
            raise ValueError("Unknown PHP release")
    elif re.fullmatch(DIGEST, tag):
        return tag
    elif not re.fullmatch(r"go(?:-[a-zA-Z0-9_.-]{1,125})?", tag):
        raise ValueError("Use go, a go- tag or a sha256 digest. Choose the php cluster for PHP.")
    manifest = subprocess.check_output(
        ["docker", "buildx", "imagetools", "inspect", f"{IMAGE}:{tag}"], text=True, timeout=90
    )
    digest = re.search(rf"^Digest:\s+({DIGEST})$", manifest, re.MULTILINE)
    if not digest:
        raise RuntimeError("Registry returned no image digest")
    return digest[1]


def previous_digest():
    # The record is the only checked-go artifact of a scheduled run.
    # Read its digest from the artifact name, never execute or unpack previous files.
    root = os.environ["GITHUB_API_URL"] + "/repos/" + os.environ["GITHUB_REPOSITORY"]
    for page in range(1, 101):
        req = Request(f"{root}/actions/artifacts?per_page=100&page={page}",
                      headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"]})
        with urlopen(req, timeout=20) as response:
            artifacts = json.load(response)["artifacts"]
        for item in artifacts:
            run = item.get("workflow_run") or {}
            if item["expired"] or run.get("head_branch") != os.environ["GITHUB_REF_NAME"]:
                continue
            match = re.fullmatch(r"checked-go-([a-f0-9]{64})-\d+-\d+", item["name"])
            if match:
                return "sha256:" + match[1]
        if len(artifacts) < 100:
            return None
    return None


def main():
    scheduled = os.environ["GITHUB_EVENT_NAME"] == "schedule"
    inputs = {} if scheduled else json.loads(os.environ["INPUTS"])
    php_only = inputs.get("cluster") == "php"
    digest = resolve(PHP_VERSION, php=True) if php_only else resolve(inputs.get("image", "go"))
    unchanged = scheduled and previous_digest() == digest
    if scheduled:
        inputs = dict(suite="hunt", cluster="hunt" if unchanged else "all")
    matrix = select(inputs)
    images = [digest]
    if any(job["cluster"] == "php" for job in matrix["include"]):
        if not php_only:
            images.append(resolve(PHP_VERSION, php=True))
        for job in matrix["include"]:
            if job["cluster"] == "php":
                job["php_digest"] = images[-1]
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print(f"digest={digest}", f"matrix={json.dumps(matrix)}", sep="\n", file=out)
    reason = "Same Go digest. Running a fresh hunt." if unchanged else "Running selected checks."
    refs = "".join(f"- `{IMAGE}@{value}`\n" for value in images)
    Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(f"{reason}\n\n{refs}")


if __name__ == "__main__":
    main()
