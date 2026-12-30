# Testbench for Coolify

Testbench checks Coolify images from a user's point of view. It signs in through Chromium, uses the public API, deploys real workloads and checks what those workloads serve.

**Status** · Phase 1 is implemented and awaits its first GitHub Actions run. All checks run on disposable GitHub-hosted runners. No local Python, Docker or Coolify setup is required.

## What we want to catch

The first target is the Go rewrite with the Svelte dashboard. We run the same scenarios on fresh installations of the same image. A test can show that a deployment finishes on PostgreSQL but stays queued on SQLite.

| Coolify image | Coolify database | Purpose |
| --- | --- | --- |
| `ghcr.io/coollabsio/coolify:go` | PostgreSQL and Redis | Test the Go rewrite |
| `ghcr.io/coollabsio/coolify:go` | SQLite without Redis | Repeat the same checks on the file-based installation |
| `ghcr.io/coollabsio/coolify:4.7.13` | PostgreSQL and Redis | Later, compare common behavior with PHP and test upgrades |

The database in this table stores Coolify's own data. Either Go installation can deploy a separate database for an application.

## GitHub Actions workflow

**Automatic runs** check the `go` tag at 00:17 and 12:17 UTC. A new image starts the standard suite. An unchanged image skips the test jobs if the last completed scheduled check used that digest. A failed assertion counts as a completed check. Missing or blocked cases leave the run incomplete. Check records expire after 30 days.

**Manual runs** start from **Actions → Test Coolify → Run workflow** once the [workflow](.github/workflows/test.yml) is on the default branch. They always run the selected checks, even for an unchanged image.

| Input | Default | Use |
| --- | --- | --- |
| Image | `go` | Use `go`, a `go-<commit>` tag or the `sha256:…` digest from a previous report |
| Database | `both` | Select `postgres`, `sqlite` or both |
| Suite | `standard` | Select `smoke`, `standard` or `full` |
| Cluster | `all` | Select a feature group such as `core` or `deployment` |
| Test ID | Empty | Run one case from the [test plan](TEST-PLAN.md) |

For example, to reproduce a failed deployment on SQLite, select its recorded image digest, choose `sqlite` and enter `DEP-01`. To compare the two databases, keep `both`.

## First run

Select `smoke` and leave the other inputs at their defaults. This runs sign-in, the project round trip and one deployment on both databases. Then run `standard` for all eight cases per database. The `full` suite has the same coverage until the slower cases are added.

Four jobs run in parallel. Each gets its own seeded production instance.

| Cluster | PostgreSQL | SQLite | What proves it works |
| --- | --- | --- | --- |
| Core | 1 job | 1 job | A user signs in, changes a project and sees the same data through the API and dashboard. |
| Deployment | 1 job | 1 job | Coolify deploys a test application. An HTTP request returns the value set for this run. |

The Actions summary compares both databases by test ID. Open the matching `results-<database>-<cluster>` artifact for timings, selected startup events and failure evidence. A browser failure can include a response timeline and a masked screenshot of the dashboard or project list. The workflow omits raw browser traces, credentials and complete container logs.

## Roadmap

1. Prove the four jobs work and measure startup and test times.
2. Expand dashboard coverage, deployment methods, databases, infrastructure and a small selection of one-click services. Start with Umami. Simulate external providers on the runner.
3. Compare shared behavior with PHP, test supported upgrades and balance shards using measured times.

Every confirmed bug gets a regression test that stays in the suite after the fix.

See the [architecture](ARCHITECTURE.md) for run selection, isolation and reporting. The [test plan](TEST-PLAN.md) lists the scenarios and expected results.

## License

[Apache License 2.0](LICENSE)
