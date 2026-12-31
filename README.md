# Testbench for Coolify

Testbench finds real bugs in Coolify before users do. It installs a published Coolify image on a disposable GitHub Actions runner, uses the public API and the dashboard like a user, deploys real workloads and checks the containers, files, databases and HTTP replies that come out of it.

Nothing runs on your computer. You need no local Python, Docker or Coolify setup.

**Results so far:** more than 60 bugs reported to [coollabsio/coolify](https://github.com/coollabsio/coolify/issues). Each one has a [tracking issue](https://github.com/ShadowsWorkshop/testbench-for-coolify/issues) here until a published image has the fix.

## What it tests

Every check can run on three fresh installations. This shows if a bug is in Coolify itself, only in the Go rewrite, or only with one database.

| Profile | Coolify image | Coolify's own database |
| --- | --- | --- |
| PHP / PostgreSQL | `ghcr.io/coollabsio/coolify`, release pinned in [ci/images.py](ci/images.py) | PostgreSQL and Redis |
| Go / PostgreSQL | `ghcr.io/coollabsio/coolify:go` | PostgreSQL and Redis |
| Go / SQLite | `ghcr.io/coollabsio/coolify:go` | SQLite, no Redis |

There are three kinds of checks:

| Kind | Where | Purpose |
| --- | --- | --- |
| Standard suite | [tests](tests), listed in the [test plan](TEST-PLAN.md) | The main user paths: sign-in, projects, deployments, databases, backups, services, restarts and recovery |
| Probes | [tests/probes](tests/probes) | More than 650 small tests. Each one checks a single behavior that looked wrong in the source or that users depend on |
| Generated cases | [ci/hunt.py](ci/hunt.py), [tests/test_fuzz.py](tests/test_fuzz.py) | Random edits from a seed, with the same inputs on every profile |

The probes cover these areas:

| Area | Examples |
| --- | --- |
| Applications | Dockerfile, Nixpacks, Railpack, static and Compose builds, archives, images, rollbacks, previews, domains, health checks |
| Git | GitHub, GitLab, Gitea and Bitbucket webhooks, pull request previews, watch paths, private repositories |
| Compose and services | Syntax compared with Docker Compose, service parts, templates, storage |
| Databases | All engines, public ports, backups, retention, S3, restore and import |
| Variables and configuration | Scopes, shared variables, magic variables, `coolify.json` plans and approvals |
| Servers | Traefik and Caddy, Swarm, cleanup, upkeep, scheduled tasks, server export |
| Interfaces | API contract, MCP tools, dashboard pages, notifications |
| Cloud providers | Hetzner, DigitalOcean, Vultr and Hostinger against a fake provider API on the runner |

## Run it

Open **Actions → Functional tests → Run workflow**. Manual runs start at once, next to each other, so start several small runs for a fast answer.

| Input | Default | Use |
| --- | --- | --- |
| Image | `go` | `go`, a `go-<commit>` tag or the `sha256:…` digest from a report. Applies to Go only |
| Database | `both` | `postgres`, `sqlite` or both |
| Suite | `standard` | `smoke`, `standard`, `full` or `hunt` |
| Cluster | `all` | One part of the suite, for example `deployment`. `php` runs PHP only, `hunt` runs the probes and generated cases |
| Test ID | Empty | One or more case IDs or probe files, separated by spaces |
| Fuzz seed | Run ID | Up to 20 decimal digits, to repeat generated inputs |

| Goal | Inputs |
| --- | --- |
| Quick check of an image | Suite `smoke` |
| All standard checks | Defaults |
| Everything | Suite `hunt` |
| One probe on all three profiles | Test ID `PRSV-01` |
| Two probes | Test ID `PRSV-01 PRSV-07` |
| One probe file | Test ID `probe-running_services` |

With the command line:

```sh
gh workflow run test.yml -f test_id="PRSV-01 PRSV-07"
```

**Scheduled runs** start at 00:17 and 12:17 UTC and check the `go` tag with a new seed. GitHub can start them late. A new digest starts every job. An unchanged digest that was already checked starts only the hunt jobs.

## Read the results

The Actions summary compares the profiles by test ID.

| Word | Meaning |
| --- | --- |
| `FAILED` | The check failed and nobody has reported it yet. The line has the last step and a fixed message |
| `KNOWN` | The failure matches a reported bug in [ci/known.py](ci/known.py). The run stays green |
| `FIXED` | A listed bug passes now. Verify the fix, close the tracking issue and remove the entry |
| `DIFF` | The same case passed on one profile and failed on another |
| `BLOCKED` | The case could not run, for example because the setup failed. This says nothing about Coolify |

Open the matching `results-…` artifact for timings, selected startup events and failure evidence. Messages are public, so they contain only fixed text, names of fields and status codes. The workflow leaves out response bodies, credentials, raw browser traces and complete container logs.

## Add a probe

1. Add a function `test_AREA_01(bench)` to a file in [tests/probes](tests/probes). The function name is the case ID. The one-line docstring is the public title.
2. Set `bench.step` before each stage and use `check` with a fixed message. Helpers are in [tests/bench.py](tests/bench.py), [tests/running.py](tests/running.py) and [tests/deployment.py](tests/deployment.py).
3. Give each case its own resources, so one bug cannot hide another. A new file `test_name.py` is a separate job with the name `probe-name`. In a run of all probes, files with fewer than five cases share one job. Files that start with `test_page_` get a browser.
4. If the file uses the fixture image, add its ID prefix to the list in [ci/prepare.sh](ci/prepare.sh).
5. Push and run it with its test ID.

A failing probe is not a bug yet. Check the source of the tested version and search for an existing report first. After the report, add the case to [ci/known.py](ci/known.py) with the exact error and the affected profiles. The probe stays in the suite after the fix.

## Generated cases

The [76 hunt cases](ci/hunt.py) cover projects, environments, Docker images, inline Dockerfiles, application variables and PostgreSQL settings. Each case plans six trials with four actions per trial and stops at its first failure. The report counts attempted actions separately from replays and flags differences in saved values, field types and validation results.

H-61 through H-72 create stopped applications. They check image references, tag lengths, port lists, Dockerfile encoding, build targets and port inference. H-73 through H-76 edit existing image applications. For live tests on both Go databases, select `lifecycle`. APP-10 switches Dockerfile stages and APP-11 switches image tags from `0` to `1`. Both check the HTTP response after each deployment.

H-57 reports how often a valid first edit persisted when a second edit failed validation. It checks the rejected item, compares results across profiles and verifies the corrected retry. Variable diagnostics include generated comments and flags only.

To compare one case, set Test ID to `H-14`, cluster to `all` and database to `both`. Use the seed, testbench revision and Go digest from the report. For a single profile, use the inputs in `H-14-replay.json`.

Open the matching artifact, such as `results-sqlite-hunt-environment` or `results-postgres-php-environment`. It includes the inputs and observations. On an assertion failure, the runner tries up to eight ordered subsequences on fresh resources, keeping the last action. The draft in `H-14-issue.md` shows the shortest sequence that reproduced the assertion or marks the original as unconfirmed. Review the draft before filing an issue. The workflow publishes no issues.

### Replay a generated case

Select `fuzz` to run only the [17 generated scenarios](tests/test_fuzz.py). A fresh run uses its run ID as the seed. All selected profiles use the same generated inputs. Each case has its own random sequence, so running one case alone preserves its inputs. The report compares the recorded steps across passing profiles.

To reproduce a failure, use the same testbench revision, image digest, suite, seed and test ID from the summary. The matching `results-<database>-fuzz` or `results-postgres-php` artifact contains a file such as `FZ-02.jsonl` with the generated input for each step. Timing and Docker-generated IDs can differ. Repeat a concurrent failure if necessary.

When a case fails, its artifact includes `<case>-replay.json` with the manual workflow inputs. Use the recorded testbench revision. PHP uses the fixed release tag, so check its digest against the report. Replaying the seed reproduces inputs but cannot guarantee concurrent request order. A `DIFF` line highlights shared cases with both a pass and a failure. A blocked job alone does not count as a difference.

The standard run includes 24 environment operations, eight pairs of concurrent project edits and four pairs of concurrent application edits per Go profile. Full runs use 96, 32 and 16 respectively. Fixed boundary cases still run with every seed. Each scenario counts once per profile, regardless of the number of inputs.

## Standard suite

The suite has 110 checks in 22 jobs. Both Go profiles run the same cases, SQLite also runs two recovery cases, and PHP repeats eight cases for comparison. `smoke` runs sign-in, a project round trip and one deployment. `full` uses the same cases with more generated edits.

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

Select `databases` to run two shards per Go profile. The `mysql` shard runs DB-04 and DB-07. The `postgres-redis` shard runs DB-01, DB-05 and DB-06. Database artifact names end in `-mysql` or `-postgres-redis`.

Select `recovery` with `both` or `sqlite` to run only the SQLite job.

Select `php` with `both` or `postgres` to run only the PHP release. Optionally enter `CORE-03`, `CORE-05`, `GO-07`, `FZ-01`, `FZ-02`, `FZ-03`, `UI-08` or `DEP-01`. With `all`, a single standard case ID selects Go only. The image input applies to Go.

If `UI-07` fails, open `UI-07-view.json` for counts of history rows, active selections, log viewers and lines. `UI-07-browser.json` records the timing of page errors, crashes and failed requests without messages or URLs.

## Private security checks

Run **Actions → Security checks → Run workflow**. This [separate workflow](.github/workflows/security.yml) also runs at 00:47 and 12:47 UTC. Each of the three profiles uses a fresh production installation and the same [policy checks](ci/security.py).

The checks cover the seeded registration setting, API enablement, saved read permission, one audit event for a project rename, and session cookie attributes including a 17-minute expiry. They check settings, permissions and the audit record again after restart and backup recovery. They also check the runner package pins and look for the synthetic read token in Coolify container logs. The expiry check reads the cookie metadata. It does not wait for a session to expire.

The public summary says **Private checks passed** or **Private review required**. A setup failure also requires review. Job names, timing and artifact metadata remain public. Each runner suppresses setup and scenario output, then encrypts a small JSON report to the dedicated public recipient in `ci/reports.pub` with age v1.2.1. The workflow never uploads the backup, raw logs or plaintext report. If encryption fails, the job fails without a report.

Download the `private-go_pg`, `private-go_sqlite` and `private-php_pg` artifacts within seven days. Extract them locally. To read one report in a private terminal, run the following command with the matching local identity.

```sh
age -d -i ~/.ssh/coolify-testbench-reports go_sqlite.age
```

Keep the private identity outside the repository and Actions. A fork needs its own dedicated recipient. Share reviewed findings privately. The regular functional workflow still produces public reports.

## More

The [architecture](ARCHITECTURE.md) explains run selection, isolation and reporting. The [test plan](TEST-PLAN.md) lists the standard scenarios and expected results.

## License

[Apache License 2.0](LICENSE)
