# Testbench for Coolify

Testbench checks Coolify images from a user's point of view. It signs in through Chromium, uses the public API, deploys real workloads and checks what those workloads serve.

**Status** · [The previous baseline passed 106 standard checks](https://github.com/ShadowsWorkshop/testbench-for-coolify/actions/runs/52920181062) with PHP 4.7.13. The current comparison uses the PHP release candidate pinned in [ci/images.py](ci/images.py). All checks run on disposable GitHub-hosted runners. No local Python, Docker or Coolify setup is required.

## What we want to catch

The first target is the Go rewrite with the Svelte dashboard. We run the same scenarios on fresh installations of the same image. A test can show that a deployment finishes on PostgreSQL but stays queued on SQLite.

| Coolify image | Coolify database | Purpose |
| --- | --- | --- |
| `ghcr.io/coollabsio/coolify:go` | PostgreSQL and Redis | Test the Go rewrite |
| `ghcr.io/coollabsio/coolify:go` | SQLite without Redis | Repeat the same checks on the file-based installation |
| `ghcr.io/coollabsio/coolify:4.8.0-rc.2.20261230.1` | PostgreSQL and Redis | Compare API, Livewire and deployment behavior with Go |

The database in this table stores Coolify's own data. Either Go installation can deploy a separate database for an application.

## Private security regressions

Run **Actions → Security checks → Run workflow**. This [separate workflow](.github/workflows/security.yml) also runs at 00:47 and 12:47 UTC. Each of the three profiles uses a fresh production installation and the same [policy checks](ci/security.py).

The checks cover the seeded registration setting, API enablement, saved read permission, one audit event for a project rename, and session cookie attributes including a 17-minute expiry. They check settings, permissions and the audit record again after restart and backup recovery. They also check the runner package pins and look for the synthetic read token in Coolify container logs. The expiry check reads the cookie metadata. It does not wait for a session to expire.

The public summary says **Private checks passed** or **Private review required**. A setup failure also requires review. Job names, timing and artifact metadata remain public. Each runner suppresses setup and scenario output, then encrypts a small JSON report to the dedicated public recipient in `ci/reports.pub` with age v1.2.1. The workflow never uploads the backup, raw logs or plaintext report. If encryption fails, the job fails without a report.

Download the `private-go_pg`, `private-go_sqlite` and `private-php_pg` artifacts within seven days. Extract them locally. To read one report in a private terminal, run the following command with the matching local identity.

```sh
age -d -i ~/.ssh/coolify-testbench-reports go_sqlite.age
```

Keep the private identity outside the repository and Actions. A fork needs its own dedicated recipient. Share reviewed findings privately. The regular functional workflow still produces public reports.

## GitHub Actions workflow

**Automatic runs** check the `go` tag at 00:17 and 12:17 UTC with a fresh seed. A new digest or a missing check record starts every test job. A matching completed digest starts only the hunt jobs. A failed assertion counts as a completed check. Missing or blocked cases leave the run incomplete. Check records expire after 30 days.

**Manual runs** start from **Actions → Functional tests → Run workflow**. The [workflow](.github/workflows/test.yml) always runs the selected checks, even for an unchanged image. Run titles show the suite or case ID, any selected cluster, the database selection and the run number.

| Input | Default | Use |
| --- | --- | --- |
| Image | `go` | Use `go`, a `go-<commit>` tag or the `sha256:…` digest from a previous report |
| Database | `both` | Select `postgres`, `sqlite` or both |
| Suite | `standard` | Select `smoke`, `standard`, `full` or `hunt` |
| Cluster | `all` | Select `core`, `deployment`, `compose`, `databases`, `services`, `runtime`, `applications`, `lifecycle`, `fuzz`, `recovery`, `php` or `hunt` |
| Test ID | Empty | Run one case from the [test plan](TEST-PLAN.md) |
| Fuzz seed | Run ID | Enter up to 20 decimal digits to repeat generated inputs |

For example, to reproduce a failed deployment on SQLite, select its recorded image digest, choose `sqlite` and enter `DEP-01`. To compare the two databases, keep `both`.

## Hunt

Select suite `hunt` and leave cluster set to `all` for every check, with up to 20 jobs running at once. Select cluster `hunt` alone to run the generated checks and the probes.

The [76 cases](ci/hunt.py) cover projects, environments, Docker images, inline Dockerfiles, application variables and PostgreSQL settings. Go on PostgreSQL, Go on SQLite and PHP on PostgreSQL receive the same inputs. Each case plans six trials with four actions per trial, for 5,472 actions across all profiles. A case stops at its first failure. The report counts attempted actions separately from diagnostic replays and flags differences in saved values, field types and validation results.

### Probes

[tests/probes](tests/probes) holds one test for each suspected bug, found by reading the Coolify source. Each probe checks one behavior on its own resources, so one bug cannot hide another. Probes run in the hunt cluster on all three profiles.

To add one, write a `test_AREA_01(bench)` function with a one-line docstring in a file there. The planner uses the function name as the case ID and the docstring as the title.

### Known issues

[ci/known.py](ci/known.py) lists the bugs already reported to Coolify, with the case, the affected profiles and the exact error. A matching failure shows as `known` with a link to the report, and the run stays green. Any other error in the same case still fails the run.

When a listed case passes, the summary shows `FIXED`. Verify the fix, close the tracking issue and remove the entry. A later regression then fails the run again.

### Docker cases

H-61 through H-72 create stopped applications. They check image references, tag lengths, port lists, Dockerfile encoding, build targets and port inference. H-73 through H-76 edit existing image applications. For live tests on both Go databases, select `lifecycle`. APP-10 switches Dockerfile stages and APP-11 switches image tags from `0` to `1`. Both check the HTTP response after each deployment.

H-57 reports how often a valid first edit persisted when a second edit failed validation. It checks the rejected item, compares results across profiles and verifies the corrected retry. Variable diagnostics include generated comments and flags only.

To compare one case, set Test ID to `H-14`, cluster to `all` and database to `both`. Use the seed, testbench revision and Go digest from the report. For a single profile, use the inputs in `H-14-replay.json`.

Open the matching artifact, such as `results-sqlite-hunt-environment` or `results-postgres-php-environment`. It includes the inputs and observations. On an assertion failure, the runner tries up to eight ordered subsequences on fresh resources, keeping the last action. The draft in `H-14-issue.md` shows the shortest sequence that reproduced the assertion or marks the original as unconfirmed. Review the draft before filing an issue. The workflow publishes no issues.

## First run

Select `smoke` and leave the other inputs at their defaults. This runs sign-in, the project round trip and one deployment on both databases. Select `standard` for 110 checks. Both Go profiles run 50 shared cases. SQLite also runs two recovery cases. PHP repeats six API cases, a project edit and a deployment on PostgreSQL. The `full` suite uses the same case IDs and increases the number of generated edits.

Smoke uses four Go jobs. Standard and full use 22 test jobs with up to 20 running at once. Each runner installs tools, starts a fresh production instance and prepares fixtures in parallel. The setup log shows the time for each task.

| Cluster | PostgreSQL | SQLite | What proves it works |
| --- | --- | --- | --- |
| Core | 1 job | 1 job | A user signs in, finds the same project in grid and table views, and resets or saves edits on desktop and mobile layouts. |
| Deployment | 1 job | 1 job | Check live HTTP responses after deployment, build failure recovery and cancellation of an active replacement. |
| Compose | 1 job | 1 job | A gateway retrieves the expected value from another container by service name. |
| Databases | 2 jobs | 2 jobs | PostgreSQL, MySQL and Redis retain data across restarts. PostgreSQL and MySQL backups restore the original rows in fresh instances. |
| Services | 1 job | 1 job | Umami starts from the dashboard and API, answers its heartbeat and retains data after restart. |
| Runtime | 1 job | 1 job | Workers pause, resume, resize and retry failed tasks. Concurrent writes persist and project data survives a Coolify restart. |
| Applications | 1 job | 1 job | Check Docker image parsing, queue cancellation, project variables, manual task execution and deployment history. |
| Lifecycle | 1 job | 1 job | Rollback serves the earlier image, restart keeps it, and a named volume retains data across container replacement. |
| Fuzz | 1 job | 1 job | Check edits, conflicting saves, deleted resources, tag normalization, database settings, dashboard search, bad releases and live container configuration. |
| Recovery | — | 1 job | Coolify rejects a damaged SQLite backup, restores a valid snapshot and completes a fresh deployment. |
| PHP 4.8.0-rc.2.20261230.1 | 1 job | — | Check environment lookup, permissions, project edits, validation, concurrent saves, desktop and mobile forms, deployment logs and the live HTTP response. |

Select `databases` to run two shards per Go profile. The `mysql` shard runs DB-04 and DB-07. The `postgres-redis` shard runs DB-01, DB-05 and DB-06. Database artifact names end in `-mysql` or `-postgres-redis`.

Select `recovery` with `both` or `sqlite` to run only the SQLite job.

Select `php` with `both` or `postgres` to run only PHP 4.8.0-rc.2.20261230.1. Optionally enter `CORE-03`, `CORE-05`, `GO-07`, `FZ-01`, `FZ-02`, `FZ-03`, `UI-08` or `DEP-01`. With `all`, a single standard case ID selects Go only. The image input applies to Go.

The Actions summary compares the selected Go and PHP profiles by test ID. Open the matching `results-<database>-<cluster>` artifact for timings, selected startup events and failure evidence. A browser failure can include a response timeline and a masked screenshot of the dashboard or project list. The workflow omits raw browser traces, credentials and complete container logs.

If `UI-07` fails, open `UI-07-view.json` for counts of history rows, active selections, log viewers and lines. `UI-07-browser.json` records the timing of page errors, crashes and failed requests without messages or URLs.

## Replay a generated case

Select `fuzz` to run only the [17 generated scenarios](tests/test_fuzz.py). A fresh run uses its run ID as the seed. All selected profiles use the same generated inputs. Each case has its own random sequence, so running one case alone preserves its inputs. The report compares the recorded steps across passing profiles.

To reproduce a failure, use the same testbench revision, image digest, suite, seed and test ID from the summary. The matching `results-<database>-fuzz` or `results-postgres-php` artifact contains a file such as `FZ-02.jsonl` with the generated input for each step. Timing and Docker-generated IDs can differ. Repeat a concurrent failure if necessary.

When a case fails, its artifact includes `<case>-replay.json` with the manual workflow inputs. Use the recorded testbench revision. PHP uses the fixed release tag, so check its digest against the report. Replaying the seed reproduces inputs but cannot guarantee concurrent request order. A `DIFF` line highlights shared cases with both a pass and a failure. A blocked job alone does not count as a difference.

The standard run includes 24 environment operations, eight pairs of concurrent project edits and four pairs of concurrent application edits per Go profile. Full runs use 96, 32 and 16 respectively. Fixed boundary cases still run with every seed. Each scenario counts once per profile, regardless of the number of inputs.

## Roadmap

1. Measure the slowest jobs and split long clusters when that reduces total time.
2. Expand dashboard coverage, deployment methods, backup and restore, and infrastructure. Simulate external providers on the runner.
3. Compare redeployments and failure recovery on PHP and Go, then test supported upgrades to Go.

Every confirmed bug gets a regression test that stays in the suite after the fix.

See the [architecture](ARCHITECTURE.md) for run selection, isolation and reporting. The [test plan](TEST-PLAN.md) lists the scenarios and expected results.

## License

[Apache License 2.0](LICENSE)
