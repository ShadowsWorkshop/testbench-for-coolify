"""Run on the planner before launching any Coolify jobs."""
import ast
import io
import json
import os
import tempfile
import unittest
from base64 import b64decode
from collections import Counter
from contextlib import chdir, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import sqlite_errors
from hunt import HUNTS, TRIALS, sequence, shortest
from known import ALL, GO, KNOWN, known_issue
from plan import BROWSER, GENERATED, PHP_CASES, PHP_VERSION, SMALL, main, previous_digest, resolve, select
from probes import PROBES, find
from report import DESCRIPTIONS, evaluate, main as report_main

DIGEST = "sha256:" + "a" * 64
PHP_DIGEST = "sha256:" + "b" * 64
_SIZES = Counter(shard for shard, _ in PROBES.values())
_SMALL = {shard for shard, size in _SIZES.items() if size < SMALL and not shard.startswith("probe-page")}
PROBE_SHARDS = len(_SIZES) - len(_SMALL) + bool(_SMALL)


class WorkflowTests(unittest.TestCase):
    def test_image_and_completed_record(self):
        manifest = f"Name: ghcr.io/coollabsio/coolify:go\nDigest:    {DIGEST}\n"
        with patch("plan.subprocess.check_output", return_value=manifest):
            self.assertEqual(resolve("go"), DIGEST)
        marker = dict(name="checked-go-" + DIGEST[7:] + "-42-1", expired=False,
                      workflow_run={"head_branch": "main"})
        artifacts = [dict(marker, expired=True), dict(marker, name="results-sqlite-core"), marker]
        with patch.dict(os.environ, GITHUB_API_URL="https://example.invalid",
                        GITHUB_REPOSITORY="fixture/test", GH_TOKEN="fixture", GITHUB_REF_NAME="main"):
            with patch("plan.urlopen", return_value=io.StringIO(json.dumps({"artifacts": artifacts}))):
                self.assertEqual(previous_digest(), DIGEST)

    def test_sqlite_errors(self):
        log = ("2027-01-01 06:57:24  server    web: GET project/{project_uuid}/new: runtimestore: the command strlen "
               "is not supported\n"
               "2027-01-01 06:57:25  server    database: SQLite cannot run this statement: only = ANY and <> ALL are "
               "supported in: SELECT id\n2027-01-01 06:57:25  server     FROM applications WHERE name LIKE ANY($1)\n"
               "2027-01-01 06:57:26  server    sql: bad value for a@example.com abcdefghij0123456789abcd\n"
               "2027-01-01 06:57:27  horizon   a job is complete\n")
        found = sqlite_errors.find(log + log)
        self.assertEqual(list(found.values()), [2, 2, 2])
        self.assertIn("SELECT id FROM applications WHERE name LIKE ANY($1)", list(found)[1])
        self.assertEqual(list(found)[2], "sql: bad value for <email> <id>")
        lines = sqlite_errors.merge([("one", found), ("two", {list(found)[0]: 1})])
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("SQLITE 3x in one, two: web: GET project"))

    def test_matrix(self):
        jobs = select({})["include"]
        self.assertEqual(len(jobs), 22)
        self.assertEqual(sum(len(j["cases"]) for j in jobs), 110)
        for cluster in ("compose", "services", "runtime", "applications", "lifecycle", "fuzz"):
            group = select({"cluster": cluster})["include"]
            self.assertEqual([j["database"] for j in group], ["postgres", "sqlite"])
            self.assertEqual(group[0]["cases"], group[1]["cases"])
        smoke = select({"suite": "smoke"})["include"]
        self.assertEqual(len(smoke), 4)
        self.assertEqual(sum(len(j["cases"]) for j in smoke), 6)
        self.assertTrue(all(j["browser"] for j in smoke))
        runtime = select({"cluster": "runtime"})["include"][0]
        self.assertEqual(runtime["cases"], ["GO-04", "GO-01", "GO-02", "GO-03"])
        self.assertTrue(runtime["browser"])
        one = select(dict(database="sqlite", test_id="DEP-01"))
        self.assertEqual(one["include"], [dict(database="sqlite", cluster="deployment",
                                               cases=["DEP-01"], browser=True)])
        with self.assertRaises(ValueError):
            select(dict(test_id="DEP-01", cluster="core"))
        with self.assertRaises(ValueError):
            select(dict(test_id="unknown"))
        with self.assertRaises(ValueError):
            resolve("other/repository:go")

    def test_database_shards(self):
        jobs = select(dict(cluster="databases"))["include"]
        self.assertEqual(len(jobs), 4)
        for db in ("postgres", "sqlite"):
            groups = {j["shard"]: j["cases"] for j in jobs if j["database"] == db}
            self.assertEqual(groups, {"mysql": ["DB-04", "DB-07"],
                                      "postgres-redis": ["DB-01", "DB-05", "DB-06"]})
            for shard, cases in groups.items():
                for case in cases:
                    single, = select(dict(database=db, test_id=case))["include"]
                    self.assertEqual(single, dict(database=db, cluster="databases", shard=shard,
                                                  cases=[case], browser=False))

    def test_php_comparison(self):
        php = select({"cluster": "php"})["include"]
        self.assertEqual(php, [dict(database="postgres", cluster="php", cases=PHP_CASES, browser=True)])
        self.assertEqual(len(PHP_CASES), 8)
        self.assertEqual(BROWSER.intersection(PHP_CASES), {"DEP-01", "UI-08"})
        for case in PHP_CASES:
            single, = select(dict(cluster="php", test_id=case))["include"]
            self.assertEqual(single, dict(php[0], cases=[case], browser=case in BROWSER))
        for inputs in (dict(database="sqlite"), dict(test_id="UI-01")):
            with self.assertRaises(ValueError):
                select(dict(inputs, cluster="php"))
        with self.assertRaises(ValueError):
            resolve(PHP_VERSION)
        with self.assertRaises(ValueError):
            resolve("go", php=True)

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "GITHUB_OUTPUT": tmp + "/output", "GITHUB_STEP_SUMMARY": tmp + "/summary",
            "GITHUB_EVENT_NAME": "workflow_dispatch", "INPUTS": json.dumps({"image": DIGEST, "suite": "hunt"}),
        }), patch("plan.subprocess.check_output", return_value=f"Digest: {PHP_DIGEST}") as inspect:
            main()
            self.assertEqual(inspect.call_count, 1)
            self.assertTrue(inspect.call_args.args[0][-1].endswith(":" + PHP_VERSION))
            outputs = dict(line.split("=", 1) for line in Path(tmp + "/output").read_text().splitlines())
            jobs = json.loads(outputs["matrix"])["include"]
            self.assertEqual(outputs["digest"], DIGEST)
            php_jobs = [job for job in jobs if job["cluster"] == "php"]
            self.assertEqual(php_jobs[0], dict(php[0], php_digest=PHP_DIGEST))
            self.assertEqual(len(php_jobs), 7 + PROBE_SHARDS)
            self.assertTrue(all(job["php_digest"] == PHP_DIGEST for job in php_jobs))
            self.assertFalse(any("php_digest" in job for job in jobs if job["cluster"] != "php"))
            environments, = [job for job in php_jobs if job.get("shard") == "environment"]
            self.assertTrue({"H-12", "H-13", "H-14"} <= set(environments["cases"]))

    def test_fuzz_replay(self):
        for seed in ("-1", "1.2", "x", "1" * 21):
            with self.assertRaises(ValueError):
                select(dict(fuzz_seed=seed))
        for case in ("FZ-03", "FZ-07", "FZ-09", "FZ-10", *(f"FZ-{i}" for i in range(11, 18))):
            jobs = select(dict(test_id=case, fuzz_seed="00042", suite="full"))["include"]
            self.assertEqual([job["database"] for job in jobs], ["postgres", "sqlite"])
            for job in jobs:
                self.assertEqual(job["cases"], [case])
                self.assertEqual(job["browser"], case == "FZ-07")

    def test_sqlite_recovery_only(self):
        recovery = select({"cluster": "recovery"})["include"]
        self.assertEqual(recovery, [dict(database="sqlite", cluster="recovery",
                                         cases=["GO-06", "GO-05"], browser=False)])
        for case in ("GO-05", "GO-06"):
            single = select({"test_id": case})["include"]
            self.assertEqual(single, [dict(recovery[0], cases=[case])])
            with self.assertRaises(ValueError):
                select({"test_id": case, "database": "postgres"})
        self.assertFalse(any(j["cluster"] == "recovery"
                             for j in select({"database": "postgres"})["include"]))

    def test_browser_selection(self):
        cases = {}
        for path in (Path(__file__).resolve().parents[1] / "tests").glob("test_*.py"):
            for fn in ast.parse(path.read_text()).body:
                if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test_"):
                    if fn.name == "test_hunt":
                        self.assertEqual([a.arg for a in fn.args.args], ["bench", "case"])
                        continue
                    case = fn.name[5:].replace("_", "-")
                    self.assertNotIn(case, cases)
                    cases[case] = any(arg.arg == "page" for arg in fn.args.args)
        planned = [case for job in select({"database": "sqlite"})["include"] for case in job["cases"]]
        self.assertCountEqual(planned, list(cases))
        self.assertCountEqual(planned + list(GENERATED), list(DESCRIPTIONS))
        for case, browser in cases.items():
            job = select({"test_id": case})["include"][0]
            self.assertEqual(job["browser"], browser, case)

    def test_schedule_always_hunts(self):
        hunts = 18 + 3 * PROBE_SHARDS
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "GITHUB_OUTPUT": tmp + "/output", "GITHUB_STEP_SUMMARY": tmp + "/summary", "INPUTS": "{}",
        }), patch("plan.resolve", return_value=DIGEST), patch("plan.previous_digest") as previous:
            for event, old, count in [("schedule", DIGEST, hunts), ("schedule", None, hunts + 22),
                                      ("schedule", "older", hunts + 22), ("workflow_dispatch", DIGEST, 22)]:
                previous.return_value = old
                os.environ["GITHUB_EVENT_NAME"] = event
                Path(tmp + "/output").write_text("")
                main()
                outputs = dict(line.split("=", 1) for line in Path(tmp + "/output").read_text().splitlines())
                jobs = json.loads(outputs["matrix"])["include"]
                self.assertEqual(len(jobs), count)
                self.assertEqual(sum("php_digest" in j for j in jobs), {hunts: hunts // 3, 22: 1, hunts + 22: hunts // 3 + 1}[count])

    def test_hunt_matrix_and_generation(self):
        jobs = select(dict(suite="hunt"))["include"]
        self.assertEqual(sum(len(j["cases"]) for j in jobs), 338 + 3 * len(PROBES))
        self.assertEqual(len({(j["database"], j["cluster"], j.get("shard")) for j in jobs}), 40 + 3 * PROBE_SHARDS)
        hunts = select(dict(cluster="hunt"))["include"]
        self.assertEqual(len(hunts), 18 + 3 * PROBE_SHARDS)
        hunts = [job for job in hunts if not job["shard"].startswith("probe-")]
        sizes = dict(project=13, environment=13, application=16, database=12, variables=10, docker=12)
        self.assertTrue(all(len(job["cases"]) == sizes[job["shard"]] for job in hunts))
        for case in HUNTS:
            selected = select(dict(test_id=case))["include"]
            self.assertEqual([(j["database"], j["cluster"]) for j in selected],
                             [("postgres", "hunt"), ("sqlite", "hunt"), ("postgres", "php")])
            self.assertEqual(sum(case in job["cases"] for job in hunts), 3)
            for j in selected:
                replay = select(dict(test_id=case, database=j["database"], cluster=j["cluster"]))["include"]
                self.assertEqual(replay, [j])
            self.assertTrue(any(sequence("007", case, i) != sequence("008", case, i) for i in range(TRIALS)))
            for trial in range(TRIALS):
                script = sequence("007", case, trial)
                self.assertEqual(len(script), 4)
                self.assertEqual(script, sequence("007", case, trial))
                self.assertEqual(json.loads(json.dumps(script)), script)

    def test_several_cases_and_whole_shards(self):
        jobs = select(dict(test_id="prap-01, PRSV-01 probe-running_databases"))["include"]
        shards = {job["shard"]: job["cases"] for job in jobs}
        self.assertEqual(len(jobs), 9)
        self.assertEqual(shards["probe-running_apps"], ["PRAP-01"])
        self.assertEqual(shards["probe-running_services"], ["PRSV-01"])
        self.assertEqual(shards["probe-running_databases"],
                         [key for key, (shard, _) in PROBES.items() if shard == "probe-running_databases"])
        with self.assertRaises(ValueError):
            select(dict(test_id="PRAP-01,PRAP-99"))

    def test_docker_creation_inputs(self):
        for trial in range(TRIALS):
            def steps(case):
                return sequence("42", case, trial)

            self.assertEqual(steps("H-61")[-1]["fields"]["docker_registry_image_tag"], "0")
            for step in steps("H-62"):
                saved = step["expected"]
                self.assertEqual(step["fields"]["docker_registry_image_name"],
                                 saved["docker_registry_image_name"] + ":" + saved["docker_registry_image_tag"])
                self.assertNotIn("docker_registry_image_tag", step["fields"])
            limit, over, *_ = steps("H-64")
            self.assertEqual(len(limit["fields"]["docker_registry_image_tag"]), 128)
            self.assertEqual(len(over["fields"]["docker_registry_image_tag"]), 129)
            self.assertEqual(over["invalid"], "docker_registry_image_tag")
            for i in range(67, 73):
                for step in steps(f"H-{i}"):
                    self.assertEqual(step["action"], "dockerfile")
                    content = step["fields"]["dockerfile"]
                    if step["invalid"] == "dockerfile":
                        self.assertTrue(content.startswith("FROM scratch"))
                        continue
                    source = b64decode(content, validate=True).decode()
                    if i == 68:
                        self.assertEqual(step["expected"]["ports_exposes"], step["fields"]["ports_exposes"])
                    elif i == 70:
                        self.assertTrue(source.startswith("FROM scratch\nEXPOSE " + step["expected"]["ports_exposes"] + "\n"))

    def test_shorten_without_losing_the_trigger(self):
        steps = sequence("9", "H-08", 0)
        self.assertEqual(shortest(steps, lambda seq: steps[2] in seq), steps[2:])
        self.assertIsNone(shortest(steps, lambda seq: False))
        lifecycle = sequence("9", "H-17", 0)[:3]
        self.assertEqual(shortest(lifecycle, lambda seq: True), lifecycle[1:])
        for case in ("H-45", "H-46"):
            stale = sequence("9", case, 0)
            self.assertEqual(stale[0]["fields"]["name"], stale[2]["name"])
            self.assertEqual(shortest(stale, lambda seq: True), stale)

    def test_rejected_edits_have_distinct_values(self):
        for i in range(TRIALS):
            for case in ("H-37", "H-38", "H-39", "H-40"):
                edits = sequence("9", case, i)
                for valid, blank in (edits[:2], edits[2:]):
                    self.assertTrue(valid["fields"]["name"].strip())
                    self.assertFalse(blank["fields"]["name"].strip())
                    self.assertEqual(blank["status"], 422)
            for case in ("H-47", "H-48"):
                first, _, invalid, _ = sequence("9", case, i)
                self.assertNotEqual(first["fields"]["limits_memory"], invalid["fields"]["limits_memory"])
                self.assertEqual(invalid["status"], 422)

    def test_independent_whitespace_and_bulk_retry(self):
        for case in ("H-49", "H-50"):
            first, spaces, recovery, tab = sequence("9", case, 0)
            for step in (spaces, tab):
                self.assertTrue(step["fields"]["name"].isspace())
                self.assertEqual(step["status"], 422)
            self.assertNotEqual(first["fields"], recovery["fields"])
        for case, index in (("H-56", 0), ("H-57", 1)):
            bad, fixed, reversed_batch, retry = sequence("9", case, 0)
            self.assertEqual(bad["status"], 422)
            self.assertEqual(len(bad["data"][index]["comment"]), 257)
            self.assertEqual(bad["data"][1-index], fixed["data"][1-index])
            self.assertEqual(bad.get("check_first", False), index == 1)
            self.assertEqual(fixed["data"], reversed_batch["data"][::-1])
            self.assertEqual(fixed, retry)

    def test_bulk_observation_summary(self):
        matrix = select(dict(test_id="H-57", database="sqlite"))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, FUZZ_SEED="7"):
            root = Path(tmp)
            job, = matrix["include"]
            (root / "job.json").write_text(json.dumps(dict(job, digest=DIGEST, elapsed=1)))
            (root / "cases.json").write_text(json.dumps([dict(id="H-57", status="passed", seconds=1)]))
            scripts = [sequence("7", "H-57", i) for i in range(TRIALS)]
            (root / "H-57.json").write_text(json.dumps(scripts))
            seen = [[dict(action=s["action"], status=s["status"]) for s in steps] for steps in scripts]
            observed = root / "H-57-observed.json"
            observed.write_text(json.dumps(seen))
            self.assertEqual(evaluate(matrix, root, DIGEST)[:2], (False, False))
            for i, events in enumerate(seen):
                events[0]["first_saved"] = i != 0
            observed.write_text(json.dumps(seen))
            complete, passed, _, summary = evaluate(matrix, root, DIGEST)
            self.assertTrue(complete and passed)
            self.assertIn(f"sqlite {TRIALS - 1}/{TRIALS}", summary[2])

    def test_hunt_observations(self):
        matrix = select(dict(test_id="H-01"))
        case = "H-01"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, FUZZ_SEED="7"):
            root = Path(tmp)
            scripts = [sequence("7", case, i) for i in range(TRIALS)]
            seen = [[dict(action="patch", status=201) for step in steps] for steps in scripts]
            for job in matrix["include"]:
                path = root / f"results-{job['database']}-{job['cluster']}-project"
                path.mkdir()
                if job["cluster"] == "php":
                    job["php_digest"] = PHP_DIGEST
                meta = dict(job, digest=job.get("php_digest", DIGEST), elapsed=1)
                (path / "job.json").write_text(json.dumps(meta))
                (path / "cases.json").write_text(json.dumps([dict(id=case, status="passed", seconds=1)]))
                (path / "H-01.json").write_text(json.dumps(scripts))
                observed = path / "H-01-observed.json"
                observed.write_text(json.dumps(seen))
            complete, passed, _, summary = evaluate(matrix, root, DIGEST)
            self.assertTrue(complete and passed)
            self.assertIn("72/72", summary[1])
            seen[1][2]["status"] = 200
            observed.write_text(json.dumps(seen))
            complete, passed, _, summary = evaluate(matrix, root, DIGEST)
            self.assertTrue(complete and not passed)
            self.assertIn("DIFF H-01 postgres vs php at trial 2, step 3", summary)
            observed.write_text(json.dumps(seen[:-1]))
            self.assertEqual(evaluate(matrix, root, DIGEST)[:2], (False, False))

    def test_hunt_summary_groups_only_matching_failures(self):
        case = "H-49"
        matrix = select(dict(test_id=case))
        scripts = [sequence("7", case, i) for i in range(TRIALS)]
        step = "(trial 1, step 2, seed 7)"
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, FUZZ_SEED="7"):
            root = Path(tmp)
            for job in matrix["include"]:
                path = root / f"results-{job['database']}-{job['cluster']}-project"
                path.mkdir()
                error = "HTTP 201"
                if job["cluster"] == "php":
                    job["php_digest"] = PHP_DIGEST
                    error = "HTTP 500"
                meta = dict(job, digest=job.get("php_digest", DIGEST), elapsed=1)
                detail = f"call / {DESCRIPTIONS[case]} {step} / {error}"
                row = dict(id=case, status="failed", seconds=1, detail=detail)
                (path / "job.json").write_text(json.dumps(meta))
                (path / "cases.json").write_text(json.dumps([row]))
                (path / "H-49.json").write_text(json.dumps(scripts))
                (path / "H-49-observed.json").write_text(json.dumps([[dict(action="patch")] * 2]))
            complete, passed, table, summary = evaluate(matrix, root, DIGEST)
            self.assertTrue(complete and not passed)
            self.assertEqual(summary, [
                "0 passed, 3 failed, 0 blocked",
                "Hunt seed 7 · 6/72 generated actions attempted",
                f"Go {DIGEST}",
                f"PHP {PHP_VERSION} / PostgreSQL",
                f"FAILED H-49 postgres, sqlite: {step} / HTTP 201",
                f"FAILED H-49 php: {step} / HTTP 500",
            ])
            self.assertEqual(table.count(f"call / {DESCRIPTIONS[case]}"), 3)

    def test_probes(self):
        for case, (shard, _) in PROBES.items():
            self.assertRegex(case, r"^[A-Z0-9]+-[0-9]{2}$")
            jobs = select(dict(test_id=case))["include"]
            self.assertEqual([(j["database"], j["cluster"]) for j in jobs],
                             [("postgres", "hunt"), ("sqlite", "hunt"), ("postgres", "php")])
            self.assertTrue(all(j["shard"] == shard and j["cases"] == [case] for j in jobs))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "test_demo.py")
            path.write_text('def test_DEMO_01(bench):\n    """Save zero."""\n')
            self.assertEqual(find(Path(tmp)), {"DEMO-01": ("probe-demo", "Save zero.")})
            path.write_text("def test_DEMO_01(bench):\n    pass\n")
            with self.assertRaises(ValueError):
                find(Path(tmp))

    def test_known_cases_exist(self):
        self.assertLessEqual(KNOWN.keys(), DESCRIPTIONS.keys())

    @patch.dict("known.KNOWN", {"H-69": (13125, ALL, r"Expected ports \d+, GET returned 80"),
                                "H-13": (13119, ("php",), "PATCH projects expected HTTP 409, got 500")}, clear=True)
    def test_known_issue_needs_the_reported_error(self):
        self.assertEqual(known_issue("H-69", "php", "Expected ports 8723, GET returned 80"),
                         "coollabsio/coolify#13125")
        for case, profile, error in (
            ("H-69", "php", "Expected ports 8723, GET returned 3000"),
            ("H-69", "php", "POST applications expected HTTP 201, got 500"),
            ("H-13", "sqlite", "PATCH projects expected HTTP 409, got 500"),
            ("H-13", "php", "PATCH projects expected HTTP 409, got 500. Found 2 environments named qa-blue"),
            ("H-01", "php", "Expected ports 8723, GET returned 80"),
        ):
            self.assertIsNone(known_issue(case, profile, error))

    @patch.dict("known.KNOWN", {"APP-11": (13124, GO, "Creation lost the zero tag")}, clear=True)
    def test_known_and_fixed_issues_pass(self):
        matrix = select(dict(test_id="APP-11"))
        issue = "coollabsio/coolify#13124"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def report(**results):
                for job in matrix["include"]:
                    folder = root / f"results-{job['database']}-{job['cluster']}"
                    folder.mkdir(exist_ok=True)
                    (folder / "job.json").write_text(json.dumps(dict(job, digest=DIGEST, elapsed=1)))
                    row = dict(id="APP-11", seconds=1, detail="Creation lost the zero tag", **results[job["database"]])
                    (folder / "cases.json").write_text(json.dumps([row]))
                complete, passed, _, summary = evaluate(matrix, root, DIGEST)
                return complete, passed, summary

            known = dict(status="known", issue=issue)
            self.assertEqual(report(postgres=known, sqlite=dict(status="passed")), (True, True, [
                "1 passed, 0 failed, 0 blocked, 1 known",
                f"FIXED APP-11 sqlite: passes now, verify {issue} and update ci/known.py",
                f"KNOWN APP-11 postgres: {issue}",
            ]))
            self.assertEqual(report(postgres=known, sqlite=dict(status="failed"))[:2], (True, False))
            self.assertEqual(report(postgres=known, sqlite=dict(status="known"))[:2], (False, False))

    def test_report_summary_and_replay(self):
        for case, rounds, suite in (("FZ-01", "4", "full"), ("FZ-01", "1", "standard"),
                                    ("CORE-01", "1", None)):
            matrix = select(dict(test_id=case, database="sqlite"))
            job, = matrix["include"]
            env = {
                "MATRIX": json.dumps(matrix), "DIGEST": DIGEST,
                "GITHUB_RUN_ID": "42", "GITHUB_SHA": "abc", "GITHUB_REPOSITORY": "fixture/test",
                "GITHUB_SERVER_URL": "https://example.invalid", "GITHUB_STEP_SUMMARY": "summary",
                "GITHUB_OUTPUT": "output", "FUZZ_SEED": "00042", "FUZZ_ROUNDS": rounds,
            }
            with (self.subTest(case=case, suite=suite), tempfile.TemporaryDirectory() as tmp,
                  chdir(tmp), patch.dict(os.environ, env)):
                folder = Path("shards") / f"results-sqlite-{job['cluster']}"
                folder.mkdir(parents=True)
                (folder / "job.json").write_text(json.dumps(dict(job, digest=DIGEST, elapsed=1)))
                (folder / "cases.json").write_text(json.dumps([dict(id=case, status="passed", seconds=1)]))
                if suite:
                    (folder / f"{case}.jsonl").write_text('{"step":1}\n')
                with redirect_stdout(io.StringIO()) as log:
                    self.assertEqual(report_main(), 0)
                self.assertEqual(log.getvalue(), "SUMMARY: 1 passed, 0 failed, 0 blocked\n")
                summary = Path("summary").read_text()
                self.assertIn(DESCRIPTIONS[case], summary)
                if suite:
                    self.assertIn(f"suite `{suite}`, fuzz seed `00042`", summary)
                else:
                    self.assertNotIn("fuzz seed", summary)
                self.assertIn("complete=true", Path("output").read_text())
                self.assertEqual(json.loads(Path("checked.json").read_text())["outcome"], "Passed")

    def test_report_logs_failures_before_missing_results(self):
        matrix = select(dict(test_id="DEP-02"))
        env = {
            "MATRIX": json.dumps(matrix), "DIGEST": DIGEST, "GITHUB_RUN_ID": "42",
            "GITHUB_SHA": "abc", "GITHUB_REPOSITORY": "fixture/test",
            "GITHUB_SERVER_URL": "https://example.invalid", "GITHUB_STEP_SUMMARY": "summary",
            "GITHUB_OUTPUT": "output",
        }
        with (tempfile.TemporaryDirectory() as tmp, chdir(tmp), patch.dict(os.environ, env),
              redirect_stdout(io.StringIO()) as log):
            # PostgreSQL's artifact is missing. SQLite recorded an assertion failure.
            folder = Path("shards/results-sqlite-deployment")
            folder.mkdir(parents=True)
            meta = dict(database="sqlite", cluster="deployment", digest=DIGEST, elapsed=1)
            (folder / "job.json").write_text(json.dumps(meta))
            row = dict(id="DEP-02", status="failed", seconds=1, detail="expected 200,\r\ngot 502")
            (folder / "cases.json").write_text(json.dumps([row]))
            self.assertEqual(report_main(), 1)
            self.assertEqual(log.getvalue().splitlines(), [
                "SUMMARY: 0 passed, 1 failed, 1 blocked",
                "SUMMARY: FAILED DEP-02 sqlite/deployment: expected 200, got 502",
                "SUMMARY: INCOMPLETE postgres/deployment missing or unreadable job.json",
                "SUMMARY: BLOCKED DEP-02 postgres/deployment: Missing or invalid results",
            ])
            self.assertFalse(Path("checked.json").exists())

    def test_single_flat_artifact(self):
        matrix = select(dict(cluster="php", test_id="UI-08"))
        job, = matrix["include"]
        job["php_digest"] = PHP_DIGEST
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "job.json").write_text(json.dumps(dict(job, digest=PHP_DIGEST, elapsed=1)))
            row = dict(id="UI-08", status="failed", seconds=1, detail="Reset failed")
            (root / "cases.json").write_text(json.dumps([row]))
            complete, passed, _, summary = evaluate(matrix, root, PHP_DIGEST)
            self.assertTrue(complete)
            self.assertFalse(passed)
            self.assertIn("FAILED UI-08 postgres/php: Reset failed", summary)
            job["cases"].append("DEP-01")
            complete, passed, _, summary = evaluate(matrix, root, PHP_DIGEST)
            self.assertFalse(complete or passed)
            self.assertEqual(summary[0], "0 passed, 1 failed, 1 blocked")
            job["php_digest"] = DIGEST
            self.assertEqual(evaluate(matrix, root, PHP_DIGEST)[3][0], "0 passed, 0 failed, 2 blocked")

    @patch.dict("known.KNOWN", clear=True)
    def test_failed_case_and_incomplete_shard(self):
        matrix = select({})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for job in matrix["include"]:
                suffix = "-" + job["shard"] if "shard" in job else ""
                folder = root / f"results-{job['database']}-{job['cluster']}{suffix}"
                folder.mkdir()
                if job["cluster"] == "php":
                    job["php_digest"] = PHP_DIGEST
                meta = dict(job, digest=job.get("php_digest", DIGEST), elapsed=1)
                (folder / "job.json").write_text(json.dumps(meta))
                rows = [dict(id=case, status="passed", seconds=1) for case in job["cases"]]
                for case in job["cases"]:
                    if case.startswith("FZ-"):
                        (folder / f"{case}.jsonl").write_text('{"step":1}\n')
                path = folder / "cases.json"
                path.write_text(json.dumps(rows))
            complete, passed, table, summary = evaluate(matrix, root, DIGEST)
            self.assertTrue(complete and passed)
            self.assertEqual(summary, ["110 passed, 0 failed, 0 blocked"])
            self.assertIn(f"PHP {PHP_VERSION} / PostgreSQL", table)
            self.assertIn(f"| core | CORE-03 | {DESCRIPTIONS['CORE-03']} | " + "passed (1.0s) | " * 2
                          + "passed (1.0s) |", table)
            php = root / "results-postgres-php" / "cases.json"
            original = php.read_text()
            results = json.loads(original)
            next(row for row in results if row["id"] == "UI-08")["status"] = "failed"
            php.write_text(json.dumps(results))
            complete, passed, _, summary = evaluate(matrix, root, DIGEST)
            self.assertTrue(complete and not passed)
            self.assertIn(f"DIFF UI-08: Go / PostgreSQL passed, Go / SQLite passed, PHP {PHP_VERSION} / PostgreSQL failed",
                          summary)
            php.write_text(original)
            trace = root / "results-postgres-php" / "FZ-01.jsonl"
            trace.write_text('{"step":2}\n')
            complete, passed, _, summary = evaluate(matrix, root, DIGEST)
            self.assertFalse(complete or passed)
            self.assertIn("INCOMPLETE FZ-01 has empty or different inputs across profiles", summary)
            trace.write_text('{"step":1}\n')
            self.assertIn(f"| recovery | GO-05 | {DESCRIPTIONS['GO-05']} | — | passed (1.0s) |", table)
            path = root / "results-sqlite-recovery" / "cases.json"
            rows = json.loads(path.read_text())
            rows[0].update(status="failed", detail="known failure")
            path.write_text(json.dumps(rows))
            complete, passed, table, summary = evaluate(matrix, root, DIGEST)
            self.assertTrue(complete)
            self.assertFalse(passed)
            self.assertEqual(summary, ["109 passed, 1 failed, 0 blocked",
                                       "FAILED GO-06 sqlite/recovery: known failure"])
            self.assertIn("known failure", table)
            for invalid in [rows[:-1], rows + rows[:1], [dict(r, status="blocked") for r in rows]]:
                path.write_text(json.dumps(invalid))
                self.assertEqual(evaluate(matrix, root, DIGEST)[:2], (False, False))
            path.unlink()
            self.assertEqual(evaluate(matrix, root, DIGEST)[:2], (False, False))
