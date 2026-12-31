# Testbench architecture

The [first milestone](TEST-PLAN.md#phase-1) uses one GitHub Actions workflow with three stages. Only the middle stage needs a Coolify instance.

## Run selection

| Stage | Jobs | Output |
| --- | --- | --- |
| Plan | 1 | Immutable image reference, selected cases and expected shards |
| Test | 4 smoke, 22 standard or full, about 200 hunt | One result file per shard and diagnostics for failures |
| Report | 1 | Actions summary, overall outcome and a record of completed scheduled checks |

Use one workflow concurrency group for scheduled runs. Manual runs start at once, next to other runs. Keep the active run alive. Allow up to 20 concurrent test jobs with `fail-fast: false`. Other workflows and runner availability can affect queue time.

### Scheduled runs

1. Check `ghcr.io/coollabsio/coolify:go` twice daily, at 00:17 and 12:17 UTC (`17 0,12 * * *`).
2. Resolve the Go tag and the PHP release from [ci/images.py](ci/images.py) once each. Pin every job to the matching digest and record both digests in the report.
3. Read the most recent completed scheduled check record from this workflow's default-branch artifacts. Compare its digest with the resolved digest. On a match, run only the hunt shards with the new run ID as the seed.
4. If the digest changed or the record is missing or expired, run every job in the `hunt` suite. Fail visibly if the registry cannot resolve the image.
5. Write a new record only when all planned cases have results. A completed run with assertion failures counts as tested and remains red. A cancelled run, setup failure, timeout with missing results or incomplete report must leave the image eligible for another check.

The record contains the digest, testbench revision, run ID and outcome. The planner reads the digest from the artifact name. This design needs no repository writes. After a testbench-only change, use a manual run to test the same image again.

### Manual runs

Accept only a tag or SHA-256 digest in the fixed Coolify image repository. Validate each input before building the matrix. Do not interpolate input into shell commands. Manual runs bypass the digest check and never update the scheduled record.

The default standard and full suites include PHP on PostgreSQL. An exact `H-` ID compares all selected profiles with cluster `all`. Other exact case IDs select Go unless the cluster is `php`. The PHP cluster runs shared API, browser and deployment cases and ignores the Go image input. Reject unknown IDs, conflicting filters and empty selections, including PHP with SQLite.

| Suite | Selection | Initial wall-clock goal |
| --- | --- | --- |
| `smoke` | Startup, sign-in and one working deployment | 3–5 minutes |
| `standard` | Smoke plus routine regression cases | 10–15 minutes |
| `full` | Standard with four rounds of generated inputs for variable-length cases | 20–30 minutes |
| `hunt` | Standard plus 76 generated scenarios and all probes on three profiles | About an hour |

These are planning targets. Measure before setting time limits.

## Clusters and shards

A **cluster** groups related scenarios. A **shard** runs a subset of one cluster in one job. Keep each complete user workflow in one shard. Use readable job names such as `Go / SQLite / Deployment / 1 of 2`.

| Standard cluster | PostgreSQL | SQLite |
| --- | --- | --- |
| Core | 1 of 1 | 1 of 1 |
| Deployment | 1 of 1 | 1 of 1 |
| Compose | 1 of 1 | 1 of 1 |
| Databases | 2 shards | 2 shards |
| Services | 1 of 1 | 1 of 1 |
| Runtime | 1 of 1 | 1 of 1 |
| Applications | 1 of 1 | 1 of 1 |
| Lifecycle | 1 of 1 | 1 of 1 |
| Fuzz | 1 of 1 | 1 of 1 |
| Recovery | — | 1 of 1 |
| PHP | 1 of 1 | — |

Smoke selects only Core and Deployment. Each shard runs its cases in sequence. Each case creates its own data and must work alone. A single-case run must include its setup and cleanup.

Each probe file is one shard on each profile. GitHub allows 256 jobs in one matrix, so a run of all probes puts files with fewer than five cases into the shared shard `probe-small`. A run with a test ID keeps them separate.

The fuzz jobs run bounded stateful scenarios. A case-specific generator uses the workflow seed and the test ID. The report compares the synthetic input traces across all passing profiles for each case. The Go fuzz, Go hunt and PHP jobs set `API_RATE_LIMIT=2000` to accommodate the reads after each edit. All other jobs use Coolify’s default request limit.

Each profile has six hunt shards covering projects, environments, application edits, Docker application creation, databases and application variables. The report regenerates the inputs and checks action order and completeness. It compares observations across passing profiles and flags the first differing trial and step per comparison. A successful diagnostic replay cannot clear a failed assertion.

The runtime jobs isolate worker changes and the Coolify restart from other clusters. They check concurrent project changes, pause and resume the worker, resize a pool and retry a failed task. Tasks run on demand with automatic scheduling disabled. Each job restarts Coolify last and checks stored projects through the API and dashboard.

The lifecycle jobs use fixture tags `0`, `1` and `2` with distinct HTTP responses. The tests keep the runtime variable constant to detect image changes during rollback, restart and tag edits. A separate multistage Dockerfile serves a different prefix for each target. The storage case checks the volume name and destination in Docker, a saved file in a replacement container and the destination shown in the dashboard.

The applications jobs use a single server build slot for the cancellation case and restore the original limit afterwards. The variable case queues a pair of deployments in separate projects and checks each HTTP response.

The deployment jobs also cancel a replacement while its helper container is running. They check that the helper disappears, the original endpoint still serves the old value and a new deployment can finish. This exercises user cancellation. A worker crash during a build remains a separate scenario.

The recovery job runs only on SQLite. The test process pipes the compressed database through Docker and keeps its copy in memory. Coolify's own temporary files and pre-restore copy stay on the disposable runner. The damaged copy has a valid gzip stream and a broken SQLite header. A successful restore must recover the project under its original UUID and support a new deployment.

Each Go profile runs separate MySQL and PostgreSQL/Redis shards. The MySQL shard pulls its workload image during setup. The two restores can run in parallel on separate hosts. Selecting one case starts only its shard. Within the standard suite, the planner places the PHP and database jobs first and leaves the shorter core and recovery jobs last.

The database cases record the container start time before requesting a restart. They wait for a different start time and a healthy container before reading the marker through the native client. The service cases also check Coolify's activity result and make a direct HTTP request on the service network.

For PostgreSQL and MySQL, Coolify writes a one-time backup to the disposable server. The test edits a source row after the backup finishes. It imports the saved file through Coolify into a fresh instance in another project and queries both instances independently. The backup stays on the runner and is excluded from report artifacts.

Record setup, test and cleanup times separately. When a cluster delays the run, split the slowest scenarios across shards. Later, assign the longest measured cases first to the shard with the lowest total time. Use the same assignment for both databases and a stable ID order for ties. Compare time saved with the cost of starting another instance.

## Inside one test job

1. **Prepare the runner.** Use a fresh GitHub-hosted Linux runner. Install pinned Python dependencies while Coolify and fixtures start. Record the duration of each task and require all three to succeed before running pytest. Browser jobs install Playwright's Chromium headless shell and check that it launches. Only a failed launch triggers system package installation and a second launch check. Start only the local service fixtures this shard needs.
2. **Start Coolify.** Use a reviewed production Compose configuration with the resolved image digest. Generate fresh credentials and storage per job. Disable automatic updates. Keep the dashboard, API and test workloads on the runner's private network. On PostgreSQL runners, pull the Coolify image while PostgreSQL and Redis start. Wait for both services before starting Coolify.
3. **Seed the instance.** Set `ROOT_USERNAME`, `ROOT_USER_EMAIL` and `ROOT_USER_PASSWORD` before startup. Let Go run its production migrations, seeder and initialization. Use `coolify api:token` with explicit abilities for cases that need the API. This command also enables the API. For PHP, wait for the seeded user to join the root team. Use Artisan Tinker to enable the API and create scoped tokens.
4. **Check readiness.** Wait for `/api/health`, inspect Go migration, seeder and initialization logs for failures, then verify authenticated `GET /api/v1/version` and the seeded team. Check worker readiness before deploying. The server can accept requests while initialization is incomplete.
5. **Prepare deployment jobs.** The seeded localhost server uses an ephemeral SSH key restricted to the runner's Coolify bridge network. Check the server and destination through Coolify. Build the marker application and push it to a registry bound to the runner's loopback interface. Read the deployed container's address from Docker and check its HTTP response from the runner.
6. **Run and observe.** Use bounded waits for specific states. Stop polling on a terminal failure and retain the last observed state. Never rerun a failed assertion automatically.
7. **Finish.** Collect safe evidence before cleanup. Remove only resources owned by the case. Save results even when a test fails. The runner and all remaining containers are disposable.

### Installation profiles

| Profile | Go configuration | Evidence |
| --- | --- | --- |
| PostgreSQL | `DB_CONNECTION=pgsql` with PostgreSQL and Redis | Both services are ready and Coolify can persist and read a project. |
| SQLite | `DB_CONNECTION=sqlite` with the production SQLite Compose override | Coolify uses its mounted SQLite directory. No PostgreSQL or Redis service backs Coolify. |

SQLite stores application data, the queue and the cache in separate files. A successful project write proves little about job execution. Each Go profile must also complete a deployment. A workload such as Umami can have its own PostgreSQL container in either profile.

## Test code

Use Python with pytest for discovery and fixtures, HTTPX for API calls and Playwright for browser workflows. Keep workflow YAML focused on job selection and runner setup.

| Location | Responsibility |
| --- | --- |
| `.github/workflows/` | Schedule, manual inputs, job matrix and report |
| `ci/` | Run selection, Compose profiles, startup, diagnostics and result comparison |
| `tests/bench.py` and `tests/conftest.py` | API client, browser fixtures, waits and per-case results |
| `tests/test_<cluster>.py` | Scenarios grouped by feature with stable IDs. Suite membership is in `ci/plan.py`. |
| `fixtures/` | Small test workloads and local substitutes for external services |

Keep expected outcomes in the tests. Use shared helpers for repeated steps. Prefer browser roles and labels. Exercise dashboard-only actions through the browser. Verify a deployment with an independent HTTP request. Simulate external APIs such as SMTP delivery, S3 storage and Git hosting on the runner. Keep Coolify, its database, the worker and Docker real.

The local `source/` directory is read-only reference material. Exclude it from commits, workflow inputs and artifacts. The published testbench must work without either local checkout.

## Results and public logs

The report job runs even when a shard fails. Compare the plan with the received results. Mark missing, duplicate or unexpected cases as report errors. Show setup failures separately from product assertions. A skipped case needs a reason and cannot count as a pass.

Group results by cluster, then show PostgreSQL and SQLite side by side. Include test ID, elapsed time, failed step, expected and actual result, and a link to the job. Record the digest and testbench revision so a manual run can reproduce the failure.

Use fresh synthetic data and minimal workflow permissions. Mask generated credentials before any output. Publish only selected, sanitized log lines and screenshots. Browser traces can contain request bodies, cookies and page content. Withhold any trace or file that cannot be made safe for a public repository. Never upload environment files, browser profiles, database dumps or raw headers.

Use the GitHub Actions summary and run artifacts for reporting. No separate site is planned.
