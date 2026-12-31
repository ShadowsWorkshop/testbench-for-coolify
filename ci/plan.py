"""Select one immutable image and a small matrix on the Actions planner."""
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.request import Request, urlopen

IMAGE = "ghcr.io/coollabsio/coolify"
CASES = {
    "deployment": ["DEP-01", "DEP-02", "DEP-03", "DEP-04"],
    "compose": ["APP-02"],
    "databases": ["DB-01", "DB-04", "DB-05", "DB-06", "DB-07"],
    "services": ["SVC-01", "SVC-02"],
    "runtime": ["GO-04", "GO-01", "GO-02", "GO-03"],  # Restart Coolify last.
    "applications": ["APP-06", "APP-08"],
    "lifecycle": ["APP-05", "INF-03"],
    "fuzz": ["FZ-01", "FZ-02", "FZ-03", "FZ-04", "FZ-05", "FZ-06", "FZ-07", "FZ-08",
             "FZ-09", "FZ-10"],
    # Leave shorter jobs for the second wave when all 16 slots are occupied.
    "core": ["CORE-01", "CORE-02", "CORE-03", "CORE-04", "CORE-05", "UI-01", "UI-08", "GO-07"],
    "recovery": ["GO-06", "GO-05"],  # Check rejection before the actual restore.
}
SMOKE = {"CORE-01", "CORE-02", "DEP-01"}
BROWSER = {"CORE-01", "CORE-02", "CORE-04", "UI-01", "UI-08",
           "DEP-01", "DEP-02", "DEP-03", "SVC-01", "GO-01", "GO-03", "INF-03", "FZ-07"}
DIGEST = r"sha256:[a-f0-9]{64}"


def select(inputs):
    if not re.fullmatch(r"[0-9]{0,20}", inputs.get("fuzz_seed", "")):
        raise ValueError("Use up to 20 decimal digits for the fuzz seed")
    database = inputs.get("database", "both")
    suite = inputs.get("suite", "standard")
    cluster = inputs.get("cluster", "all")
    case = inputs.get("test_id", "").strip().upper()
    if database not in ("both", "postgres", "sqlite") or suite not in ("smoke", "standard", "full"):
        raise ValueError("Invalid database or suite")
    jobs = []
    for group, ids in CASES.items():
        if cluster not in ("all", group):
            continue
        selected = [i for i in ids if i == case] if case else [
            i for i in ids if suite != "smoke" or i in SMOKE
        ]
        for db in ("postgres", "sqlite"):
            if group == "recovery" and db != "sqlite":
                continue
            if selected and database in ("both", db):
                jobs.append(dict(database=db, cluster=group, cases=selected,
                                 browser=not BROWSER.isdisjoint(selected)))
    if not jobs:
        raise ValueError("No matching case. Check the test ID and cluster.")
    return {"include": jobs}


def resolve(tag):
    if re.fullmatch(DIGEST, tag):
        return tag
    if not re.fullmatch(r"go(?:-[a-zA-Z0-9_.-]{1,125})?", tag):
        raise ValueError("Use go, a go- tag or a sha256 digest. PHP is not supported yet.")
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
    matrix = select(inputs)
    digest = resolve(inputs.get("image", "go"))
    skip = scheduled and previous_digest() == digest
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        print(f"digest={digest}", f"skip={str(skip).lower()}", f"matrix={json.dumps(matrix)}",
              sep="\n", file=out)
    reason = "Unchanged image. Skipping completed checks." if skip else "Running selected checks."
    Path(os.environ["GITHUB_STEP_SUMMARY"]).write_text(f"{reason} `{IMAGE}@{digest}`\n")


if __name__ == "__main__":
    main()
