# Coolify test plan

Checkboxes track verification. Phase 1 covers [Core](tests/test_core.py) and [Deployment](tests/test_deployment.py). Check an item only after the case runs in GitHub Actions and the report shows the expected result for each applicable profile. Keep the ID when a test moves to another file or shard.

Run shared Go cases on **both PostgreSQL and SQLite**. A profile name always refers to Coolify's own database. Use synthetic data and a clean browser context for each case. Use the API for setup where helpful, but perform the action under test through the specified interface.

## Phase 1

The first run has two clusters on each database. Run the same cases in both profiles. API paths below use the `/api/v1` prefix unless an absolute path already starts with `/api/`.

### Setup for every shard

- [ ] Check the pulled image against the planned digest and verify the requested database profile. Fail if SQLite silently starts with PostgreSQL or Redis as a dependency.
- [ ] Wait for `GET /api/health`. Check migration, seeder and initialization results. Confirm the seeded account can obtain an API token, then read `GET /version` and `GET /teams/current`.
- [ ] Give each case a unique resource name and record its UUIDs. If setup fails, report the failed step once and mark dependent cases as blocked.

### Core

- [x] **CORE-01 · Smoke · Sign-in.** Open `/login`, sign in as the seeded owner and reach the dashboard at `/`. Open `/projects`, reload and confirm the selected team remains visible. Sign out and confirm the protected page returns to sign-in.
- [x] **CORE-02 · Smoke · Project round trip.** Create a project through the Svelte form. Find it once in `GET /projects`. Rename it with `PATCH /projects/{uuid}`, reload the dashboard project list and search for the new name. Delete it through the UI and verify it disappears from the API list.
- [x] **CORE-03 · Standard · Environments.** Create a project through `POST /projects`. Expect HTTP 201, a UUID and one `production` environment. Add `Staging` and look it up by `staging` and by UUID. Rename it, confirm its UUID is unchanged and remove it. Verify only the original `production` environment remains.
- [x] **CORE-04 · Standard · Validation.** Leave the required project name blank. Confirm the form blocks submission and the project count stays unchanged. Correct the name and submit successfully. Send a separate API request with only a description. Expect HTTP 422, a name error and no extra project.
- [x] **CORE-05 · Standard · API access.** Confirm the version endpoint requires authentication. Use a read-only token to list projects and check that a project change is refused. Verify the original project still has its old name.

### Deployment

Use a tiny HTTP application from a pinned fixture image. The response must include only a known, non-sensitive test value such as `TEST_MARKER`. Generate a different value for each deployment so a stale container cannot pass the check.

- [x] **DEP-01 · Smoke · Real deployment.** Run the complete sequence below as one case.
  1. Confirm the worker is ready. Find the seeded server and its destination. Request `POST /servers/{uuid}/validate` and wait for a usable server.
  2. Create a project and environment. Create a Docker image application with `POST /applications/dockerimage`. Set the marker with `POST /applications/{uuid}/envs`.
  3. Send `POST /deploy` with the application UUID. Match the returned `resource_uuid` and capture its `deployment_uuid`. A queued response alone cannot pass this case.
  4. Follow `GET /deployments/{uuid}` until success, failure or the deadline. Check that the dashboard shows the same deployment and its logs.
  5. Request the application from the runner. Require HTTP 200 and the exact marker. Delete the application and verify its container and endpoint disappear.
- [x] **DEP-02 · Standard · Redeploy.** Start a separate application with marker A. Edit its runtime variable through the dashboard and deploy again. Require a new deployment ID and marker B. Restart the application and confirm B remains.
- [x] **DEP-03 · Standard · Failure recovery.** Deploy a fixture with a deliberate build error. Check the deployment details and dashboard for a failed status and the known error. Fix the fixture, deploy again and verify the worker serves the new marker.
- [x] **DEP-04 · Standard · Active cancellation.** Cancel a replacement while the deployment helper is running. Check that the helper disappears and the original container still serves the live response. Deploy again and confirm that the cancelled revision stays cancelled.

### Prove the workflow

- [ ] The first scheduled run starts 37 test jobs. An unchanged completed digest starts 15 hunt jobs with a new seed. A changed digest starts all 37 again.
- [ ] Manually select `DEP-01` and SQLite on an unchanged digest. Only the SQLite deployment job runs. An unknown ID fails during planning.
- [ ] In a disposable workflow test, simulate an assertion failure in one shard. The other three finish, the summary names the failed step and the overall run fails.
- [ ] Simulate a missing result file. The summary identifies the missing shard and the next scheduled check can retry that digest.
- [ ] Inspect public output with synthetic credentials. Confirm that logs, screenshots and any retained trace contain no credentials or session data.
- [ ] Record startup, case, cleanup and total times. Identify the slowest shard before increasing parallelism.

## Phase 2

The standard suite adds [Compose](tests/test_compose.py), [databases](tests/test_databases.py), [services](tests/test_services.py), [applications](tests/test_applications.py) and [lifecycle](tests/test_lifecycle.py). The core cluster also runs [dashboard cases](tests/test_dashboard.py). The [runtime cluster](tests/test_runtime.py) checks concurrent writes, [worker controls](tests/test_workers.py) and restart persistence. These clusters run once per profile. [Recovery](tests/test_recovery.py) runs on SQLite only.

### Seeded API hunts

Run the [case catalog](ci/hunt.py) through the [hunt runner](tests/test_hunt.py) on both Go databases and PHP on PostgreSQL. Compare observations after each mutation and retain a replay for any failure.

[Hunt #26](https://github.com/ShadowsWorkshop/testbench-for-coolify/actions/runs/52930876251) passed 166 checks and failed 14. It tested PHP `4.8.0-rc.2.20261230.1` and Go `sha256:1cf9d946ace4ba3e50342c1f718756bfb7dd52a43958abf6878b753ffc8eb2e6`.

- H-13 and H-14 returned HTTP 500 on PHP. Both Go profiles returned 409.
- H-37, H-38, H-49 and H-50 saved blank project and environment names on all three profiles. GET confirmed the change for both an empty string and three spaces. The tests stopped before the tab input.
- H-57 saved the first edit in all 18 rejected batches. All corrected retries passed.

[Hunt #28](https://github.com/ShadowsWorkshop/testbench-for-coolify/actions/runs/52932944970) added the Docker cases on the same versions. It passed 313 checks and failed 25. The 14 failures from hunt #26 returned.

- H-61 saved image tag `0` as `latest` on all three profiles. APP-11 stopped at the same check on both Go databases, before its first deployment.
- H-69 ignored a lowercase `expose` instruction and saved port 80 on all three profiles. The mixed-case forms did not run.
- H-70 expected the port of the last build stage. Coolify documents the first `EXPOSE` port, so the case now expects that.

[Hunt #29](https://github.com/ShadowsWorkshop/testbench-for-coolify/actions/runs/52933719221) reran the generated cases. H-70 passed on all three profiles. H-61 saved `00`, `0001` and a version tag, then lost `0`. H-69 saved the uppercase port, then ignored `expose`.

Reported bugs are listed in [ci/known.py](ci/known.py) and no longer fail a run. Unchecked cases below stay open until the fix is verified.

- [x] **H-01 through H-09** · Round-trip project names and descriptions, reject invalid lengths and preserve concurrent edits.
- [x] **H-10 through H-12** · Check normalized environment names and exact duplicates.
- [ ] **H-13 and H-14** · Reject case-only and slash-normalized duplicates with HTTP 409.
- [x] **H-15 through H-18** · Check short names, description changes, delete and recreate, and concurrent edits.
- [x] **H-19 through H-27** · Change image tags, ports, health checks, restart counts and resource limits.
- [x] **H-28 through H-36** · Edit PostgreSQL settings before first start. Check partial changes, rejected values and concurrent edits.
- [ ] **H-37 and H-38** · Reject empty project and environment names. Check that the previous name survives.
- [x] **H-39 and H-40** · Reject empty and whitespace-only application and database names. Check that the previous name survives.
- [x] **H-41 through H-44** · Preserve numeric names and image tags, check new and old environment links after renaming, and clear database descriptions without changing the database name.
- [x] **H-45 and H-46** · Delete a project or environment, reuse the name, then submit an edit from the old record. Verify the replacement stays unchanged.
- [x] **H-47 and H-48** · Submit a valid memory change alongside an invalid decimal CPU limit. Confirm neither change persists and a corrected CPU limit saves.
- [ ] **H-49 and H-50** · Start with whitespace-only project and environment renames so the empty-string cases cannot block them.
- [x] **H-51 through H-54** · Check variable comments and build and runtime flags in production and preview. Test clearing a comment, a literal zero and the 256-character limit.
- [x] **H-55 through H-58** · Repeat and reverse batches, reject the first or last edit and verify the corrected retry. Record how often the first item persisted when the second failed.
- [x] **H-59 and H-60** · Save a comment and a build flag concurrently. Check that spaces around a duplicate key cannot create a second variable.
- [ ] **H-61** · Create Docker image applications with numeric tags, including a literal zero.
- [x] **H-62 through H-66** · Create Docker image applications with pasted references, a registry port, multiple exposed ports, and tags or ports at and beyond the limits.
- [x] **H-67 and H-68** · Check default, explicit and inferred Dockerfile ports.
- [ ] **H-69** · Compare uppercase, lowercase and mixed-case `EXPOSE` instructions.
- [x] **H-70** · Use the first `EXPOSE` port when the build and runtime stages differ.
- [x] **H-71 and H-72** · Check Dockerfile encoding and stage name validation. Read back the selected target.
- [x] **H-73 through H-76** · Edit repositories, tags and port lists. Check that rejected edits leave the old settings intact and concurrent edits both persist.

### Generated workflows

Run [the fuzz cluster](tests/test_fuzz.py) with the same seed on both profiles. Check each saved result against the requested change. Treat a matching failure on both databases as a failure.

- [x] **FZ-01** · Check project details and list after partial updates, clearing descriptions, Unicode and 255-character values.
- [x] **FZ-02** · Reject invalid lengths on create and update. Verify that a valid companion field does not change either.
- [x] **FZ-03** · Save the name and description of the same project concurrently. Require both changes.
- [x] **FZ-04** · Generate add, rename and delete operations. Compare the environment list and lookups with the expected state after every edit.
- [x] **FZ-05** · Check duplicate names after normalization, reuse after deletion and isolation between projects.
- [x] **FZ-06** · Compare literal values with quotes, dollar signs, newlines and Unicode at the API and inside a running container.
- [x] **FZ-07** · Save multilingual names at mobile and desktop widths. Reload and search for each name.
- [x] **FZ-08** · Deploy a missing tag over a healthy release. Require the original container and response after failure, then correct the tag and verify the new marker.
- [x] **FZ-09** · Apply partial edits to health check settings in a generated order. Reject invalid HTTP status codes and confirm that the companion path change is discarded.
- [x] **FZ-10** · Deploy two sets of CPU and memory limits. Verify the API values, the running container's limits, container replacement and the served response.
- [x] **FZ-11** · Read generated descriptions, restart counts and health check intervals back from the application API. Check the values and their types.
- [x] **FZ-12** · Clear a description with an empty string and null. Save zero and false over nonzero and true settings.
- [x] **FZ-13** · Use two API clients for the seeded owner to edit different application fields at the same time. Verify both edits survive.
- [x] **FZ-14** · Open an editor, delete the application in a second client, then submit the stale edit. Confirm the application stays deleted.
- [x] **FZ-15** · Submit an identical partial update three times. Verify the image tag, exposed port, health check path and restart count remain unchanged.
- [x] **FZ-16** · Edit PostgreSQL settings before first start. Reject an invalid health check interval and confirm the paired database rename did not persist.
- [x] **FZ-17** · Normalize tags with whitespace, duplicates and Unicode. Check repeated and invalid batch requests, then detach the tags.

### Dashboard and teams

- [x] **UI-01** · Switch the projects page between grid and table. Search, sort and page through a known set. Confirm the same project opens in both views.
- [ ] **UI-02** · Open a project, environment and resource from the dashboard and from the canvas. Check that both routes show the same names, counts and resource state after a change.
- [ ] **UI-03** · Invite a fixture account through the local mail service, accept the invitation and switch teams. Confirm each team sees its own projects and the selected team survives reload.
- [ ] **UI-04** · Change a member's role and verify the permitted dashboard actions and API responses for that role. Remove the member and confirm the team list updates.
- [ ] **UI-05** · Test registration on a separate unseeded instance. Complete first-run setup. Exercise password reset through the local mail service and sign in with the new password.
- [ ] **UI-06** · Create and revoke a token on the API tokens page. Verify the token works before revocation and fails afterwards. Keep token values out of recordings.
- [x] **UI-07** · Navigate between two deployments in the resource history. Verify the URL, selected row and log content change together. Reload a direct link to the older deployment.
- [x] **UI-08** · Change a setting, discard it and reload. Repeat with Save. Verify only the saved value persists. Repeat in a narrow browser viewport.

### Applications and deployment queue

- [x] **APP-01** · Create an application through the Docker image form. Paste a full reference, check the parsed fields and verify that a tag and digest cannot both be submitted.
- [x] **APP-02** · Deploy a two-container Compose fixture. Request the gateway and check that it returns the unique marker from the origin. DEP-03 covers an inline Dockerfile.
- [ ] **APP-03** · Build a small repository from a local Git fixture with Railpack and, where supported, Nixpacks. Verify the served commit marker after a second push.
- [ ] **APP-04** · Upload a static site archive, replace it and check that new files appear and removed files no longer resolve.
- [x] **APP-05** · Deploy two revisions, roll back to the earlier image and check its marker. Restart and check that the earlier image still serves requests. Stop the application, confirm its endpoint disappears and start it with the configured tag.
- [x] **APP-06** · Queue two deployments with one available slot. Cancel the waiting deployment with `POST /deployments/{uuid}/cancel`. Verify it never replaces the running revision and the next deployment can proceed.
- [ ] **APP-07** · Deploy two tagged applications together. Check both markers and confirm an untagged application keeps its previous revision.
- [x] **APP-08** · Set a shared variable for a project and reference it from one environment. Change the value, redeploy and check expansion. Confirm another project's value is unchanged.
- [x] **APP-09** · Run a scheduled task on demand. Check its execution record, completion state and exactly one observable effect in the test workload.
- [x] **APP-10** · Build a non-final Dockerfile stage. Clear the target and redeploy. Verify the HTTP marker for each stage.
- [ ] **APP-11** · Deploy the local image with tag `0`. Switch to tag `1` and verify the HTTP marker changes.

### Go workers and persistence

- [x] **GO-01** · Compare Settings → Workers with `GET /workers`. Pause and resume a worker in an isolated job. Confirm queued work waits and then completes once.
- [x] **GO-02** · Change worker slots and check the reported capacity. Induce a controlled failed job, inspect its entry and retry it after removing the cause.
- [x] **GO-03** · Create projects with mixed case, punctuation and Unicode. Verify filtered lists, ordering and stored values after restarting Coolify. Compare the two database profiles by logical record.
- [x] **GO-04** · Submit independent project changes while a deployment runs. Check all writes and the deployment result after completion. Report database lock errors separately.
- [x] **GO-05** · On SQLite, take a consistent backup with `coolify db:dump`. Change a project, restore with `coolify db:restore` and restart. Check the earlier value, then run a fresh deployment. Do not expect queued jobs or cached entries in the backup.
- [x] **GO-06** · On SQLite, attempt to restore a damaged fixture backup. Confirm the command refuses it and the original project data remains readable.
- [x] **GO-07** · Give an older environment the UUID of a newer one as its name. Verify the UUID takes precedence for lookup, rename and deletion. After deletion the same key must resolve by name.

### Databases and one-click services

- [x] **DB-01** · Deploy PostgreSQL. Write a row with `psql`, restart through Coolify and verify the row.
- [ ] **DB-02** · Back up a deployed PostgreSQL database to local S3-compatible storage. Verify the object, import into a clean database and compare the rows.
- [ ] **DB-03** · Test a database import failure with a malformed fixture. Confirm that both the activity record and dashboard report the failure and a valid import can follow.
- [x] **DB-04** · Deploy MySQL. Write a row with `mysql`, restart through Coolify and verify the row.
- [x] **DB-05** · Deploy Redis. Use `redis-cli` to set a key, restart through Coolify and verify its value.
- [x] **DB-06** · Back up PostgreSQL to the runner, change the source and restore into a fresh PostgreSQL instance. Check the original rows in the target and the edit in the source.
- [x] **DB-07** · Repeat the server backup and restore with two MySQL instances. Verify both sets of rows through the MySQL client.
- [x] **SVC-01** · Pick Umami in the one-click service UI. Check that its own PostgreSQL service becomes healthy and Umami answers `/api/heartbeat`. Repeat with SQLite as Coolify's database.
- [x] **SVC-02** · Check Umami's application and database entries through `/services/{uuid}/applications` and `/services/{uuid}/databases`. Restart the service and confirm its data persists. Delete it with its disposable storage and verify cleanup.

Keep the one-click selection small. Add a template only when it exercises behavior the current fixtures miss.

### Infrastructure and external services

- [ ] **INF-01** · Add a second disposable SSH target. Validate it, create a destination and deploy to it. Check that the workload runs only on the selected target.
  - Base the target on `docker/testing-host/Dockerfile` from the Coolify source: a container with an SSH server that Coolify adds as a server.
  - The development setup mounts the Docker socket of the host, so both servers share one Docker. Give the target its own Docker daemon, or the check for the selected target proves nothing.
- [ ] **INF-02** · Route two test hostnames through the proxy using runner-local name resolution. Restart the proxy, verify each marker and remove one route without affecting the other.
- [x] **INF-03** · Attach a persistent volume, write a marker and redeploy. Check the marker and the configured storage path in the UI.
- [ ] **INT-01** · Point email notifications at a local SMTP sink. Trigger a deployment failure and check the captured recipient, resource and outcome. No email leaves the runner.
- [ ] **INT-02** · Simulate a Git provider push for a tracked branch and an unrelated branch. Confirm only the tracked branch deploys. Use fixture repositories and identities.
- [ ] **INT-03** · Make the local storage service temporarily unavailable. Verify the backup reports failure. Restore the service and confirm a new backup succeeds.

## Phase 3

- [x] Verify PHP `4.7.13` on PostgreSQL with CORE-03, CORE-05, GO-07 and FZ-01 through FZ-03. Compare the generated inputs with both Go profiles.
- [x] Verify UI-08 and DEP-01 on PHP `4.7.13`. Reset and save a project name in Livewire at both viewport widths. Check the deployment status and logs, the HTTP marker and cleanup.
- [ ] Replay H-12 through H-14 on PHP `4.8.0-rc.2.20261230.1` with seed `52922362534`. Compare exact, case-only and slash-normalized duplicate names against the [4.7.13 hunt](https://github.com/ShadowsWorkshop/testbench-for-coolify/actions/runs/52922362534).
- [ ] **REF-01** · Run shared project, environment and deployment cases against PHP `4.8.0-rc.2.20261230.1` and Go on PostgreSQL. Compare user-visible outcomes. Normalize generated IDs, timestamps and hostnames. Record intentional differences, including Go-only worker controls.
- [ ] **REF-02** · When the upgrade path is supported, populate PHP with projects, variables, a team and a running fixture. Upgrade a disposable copy to Go on PostgreSQL. Confirm sign-in, record counts, variable expansion and a new deployment.
  - The upgrade already works with little data. Fill the PHP instance with every feature and many rows first: all resource types, teams and roles, shared variables, domains, storages, backups with history, scheduled tasks, tags, Git sources, notification channels, previews and a long deployment history.
  - Save the API answers of all resources before the upgrade and compare them afterwards. Open each page, then deploy, back up and restore on Go.
- [ ] **REF-03** · For each confirmed regression, retain the smallest reproducing case, its affected image digest and expected behavior. Verify it on the fixed image and keep it in the appropriate suite.

The reviewed installer accepts SQLite for a fresh installation and refuses a change of database on an existing instance. An in-place PostgreSQL-to-SQLite conversion is outside this plan until Coolify supports it.

## Source references

These paths refer to the Coolify `laravel-go` snapshot at `91b7f5c5cc97fc48dc5e9c9b29f6179af5083918`. They explain the planned checks. The running image digest identifies the actual build under test.

| Area | Files in Coolify |
| --- | --- |
| Image selection and startup | `.github/workflows/go-image.yaml`, `backend/README.md`, `scripts/install.sh`, `docker-compose.sqlite.yml` |
| Seeding, tokens and recovery | `backend/internal/operator/seed.go`, `token.go` and `database.go` in the same directory |
| API and web routes | `backend/routes/api.go`, `backend/routes/webhooks.go`, `backend/routes/web/web.go`, `backend/bootstrap/web/routes.json` |
| Project and environment rules | `backend/handlers/api/projects/writer.go`, `validation.go` and `environment.go` in the same directory |
| Dashboard | `resources/js/inertia/pages/` under `Auth`, `Project`, `Resource`, `Settings`, `Server` and `Team` |
| Deployment | `backend/handlers/api/deployments/deploy.go`, `backend/internal/deployqueue/queue.go`, `resources/js/inertia/components/resource-create/DockerImage.svelte` |
| Databases and services | `backend/internal/databases/engines.go`, `templates/compose/umami.yaml` |
