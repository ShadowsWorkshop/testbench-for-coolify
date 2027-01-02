"""Server > Transfer changes the Coolify manager of a host.

Use PRTR-01's two server records. Leave the control service on localhost.
PHP's exporter and importer run on a temporary copy of the data in a
transaction. A savepoint separates the sending manager's current data
from the receiving manager's older archive. Only the JSON bundle crosses
that boundary. Stop before the SSH claim. No host or volume is copied.

The Transfer back dialog promises all changes made on the other instance
(resources/views/livewire/server/transfer.blade.php:48-52,76-78 and
resources/js/inertia/pages/Server/Transfer.svelte:172,192).
"""

from functools import wraps
import re
import signal
import subprocess

import httpx
import pytest

from ..bench import CheckFailed, check, docker, name
from . import test_storage_backups as storage
from . import test_transfer


@pytest.fixture(scope="module")
def records(instance):
    if not instance.php:
        pytest.skip("The Go release has no standalone server export and import command")
    # Create PRTR-01's records once, inside the first selected case's time limit.
    return []


def _bounded(case):
    def expired(*_):
        raise CheckFailed("The current transfer step took more than 105 seconds")

    @wraps(case)
    def run(bench, records):
        previous = signal.signal(signal.SIGALRM, expired)
        try:
            signal.alarm(105)
            if not records:
                records.extend(test_transfer._server_records(bench))
            case(bench, records)
        except (subprocess.SubprocessError, httpx.HTTPError):
            raise CheckFailed("The transfer fixture command or API request did not complete") from None
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, previous)

    return run


# Keep all data, including the transfer bundle, inside the test container.
# The archive replacement uses the normal deleteArchive implementation.
_SETUP = r"""
$stage = 1;
$result = '';
DB::beginTransaction();
try {
    app()->instance(\App\Services\ServerTransfer\ServerTransferClaimer::class,
        new class extends \App\Services\ServerTransfer\ServerTransferClaimer {
            public function claim(\App\Models\Server $server): array {
                throw new \RuntimeException('fixture-stop-before-ssh');
            }
        });
    $server = \App\Models\Server::whereUuid($ids[0])->firstOrFail();
    $destination = $server->standaloneDockers()->firstOrFail();
    $project = \App\Models\Project::whereUuid($ids[1])->firstOrFail();
    $production = $project->environments()->where('uuid', $ids[2])->firstOrFail();
    $application = fn () => \App\Models\Application::whereUuid($ids[3])->firstOrFail();
    $database = fn () => \App\Models\StandalonePostgresql::whereUuid($ids[4])->firstOrFail();
    $control = function () use ($ids) {
        $service = \App\Models\Service::whereUuid($ids[5])->firstOrFail();
        $web = $service->applications()->where('name', 'web')->firstOrFail();
        $file = $web->fileStorages()->where('mount_path', '/transfer-bind')->firstOrFail();
        return [$service->server_id, $service->destination_id, $service->docker_compose_raw,
                $web->image, $file->fs_path, $file->mount_path];
    };
    $original = $control();
    if (!$server->id || $original[0] == $server->id || !$original[2] || !$original[4]) {
        throw new \RuntimeException();
    }
    $placement = ['destination_id' => $destination->id, 'destination_type' => $destination->getMorphClass()];
    $moved = fn ($row) => $row->destination->server->uuid === $server->uuid
        && $row->destination->server->id != $server->id;
    $stage = 2;
"""

_MOVE = r"""
    $stage = 4;
    $bundle = app(\App\Services\ServerTransfer\ServerTransferExporter::class)->export($server->fresh());
    $bundle = json_decode(json_encode($bundle, JSON_THROW_ON_ERROR), true, 512, JSON_THROW_ON_ERROR);
    DB::rollBack();
    $stage = 5;
    app(\App\Services\ServerTransfer\ServerTransferClaimer::class)->markTransferred($server->fresh());
    $stage = 6;
    $receipt = app(\App\Services\ServerTransfer\ServerTransferImporter::class)->import($bundle, $server->team_id);
    $stage = 7;
    if ($receipt['server_uuid'] !== $server->uuid || $receipt['claimed'] ||
        !str_contains(implode(' ', $receipt['warnings']), 'fixture-stop-before-ssh')) {
        throw new \RuntimeException();
    }
    $stage = 8;
"""

_END = r"""
    $stage = 9;
    if ($original !== $control()) { throw new \RuntimeException(); }
    $result = implode('', array_map(fn ($ok) => $ok ? '1' : '0', $checks));
    $stage = 0;
} catch (\Throwable $error) {
    $result = match (true) {
        $error instanceof \Illuminate\Validation\ValidationException => 'validation',
        $error instanceof \Illuminate\Database\Eloquent\ModelNotFoundException => 'missing row',
        $error instanceof \Illuminate\Database\QueryException => 'database query',
        $error instanceof \TypeError => 'type error',
        $error instanceof \BadMethodCallException => 'unknown method',
        default => 'unexpected state',
    };
} finally {
    DB::rollBack(0);
}
echo 'PRPJ_RESULT:'.$stage.':'.$result.PHP_EOL;
"""


def _transfer(bench, ids, prepare, changes, compare):
    check(all(re.fullmatch(r"[A-Za-z0-9_-]+", value) for value in ids), "Unexpected fixture identifier")
    bench.step = "Compare the exported resources with the imported records and the service left on localhost"
    args = "$ids = ['" + "','".join(ids) + "'];\n"
    script = args + _SETUP + prepare + "\nDB::beginTransaction();\n$stage = 3;\n" + changes + _MOVE + compare + _END
    output = docker("exec", "coolify", "php", "artisan", "tinker", "--execute", script)
    match = re.search(r"^PRPJ_RESULT:([0-9]):([01]+|[a-z ]+)$", output, re.M)
    check(match, "The PHP transfer did not return comparison flags")
    steps = ("complete", "load control records", "prepare archive", "save and check source data",
             "export and encode", "archive server", "replace archive and import", "check import receipt",
             "read target resources", "verify the original service and its file mount")
    check(match[1] == "0", f"Transfer fixture failed at {steps[int(match[1])]} ({match[2]})")
    return tuple(bit == "1" for bit in match[2])


@_bounded
def test_PRPJ_01(bench, records):
    """Keep two environments separate when the old name is reused before a server transfers back."""
    # PHP ServerTransferImporter.php:1106-1132, Go servertransfer/import_server.go:292-310.
    # A match by UUID keeps the old name. A later match by that name can take the same row.
    placed, intact, separate, names, identities = _transfer(bench, records, r"""
    $old = $project->environments()->create(['name' => 'staging']);
    $place = $placement + ['environment_id' => $old->id];
    \App\Models\Application::whereUuid($ids[3])->update($place);
    \App\Models\StandalonePostgresql::whereUuid($ids[4])->update($place);
    $settings = function () use ($application, $database) {
        $app = $application();
        $db = $database();
        return [$app->fqdn, $app->tags()->pluck('name')->all(),
                $app->persistentStorages()->firstOrFail()->mount_path,
                $app->fileStorages()->firstOrFail()->content,
                $app->scheduled_tasks()->firstOrFail()->frequency,
                $db->image, $db->scheduledBackups()->firstOrFail()->frequency];
    };
    """, r"""
    $old->update(['name' => 'qa']);
    $new = $project->environments()->create(['name' => 'staging']);
    $database()->update(['environment_id' => $new->id]);
    $expected = [$old->uuid, $new->uuid];
    $before = $settings();
    if ($application()->environment->name !== 'qa' || $database()->environment->name !== 'staging'
        || $old->uuid === $new->uuid || !$before[0] || count($before[1]) !== 1
        || $before[2] !== '/transfer-data' || $before[3] !== 'fixture') {
        throw new \RuntimeException();
    }
    """, r"""
    $app = $application();
    $db = $database();
    $checks = [$moved($app) && $moved($db), $settings() === $before,
        $app->environment_id != $db->environment_id,
        $app->environment->name === 'qa' && $db->environment->name === 'staging',
        [$app->environment->uuid, $db->environment->uuid] === $expected];
    """)
    check(placed, "The application and database did not both reach the imported server")
    check(intact, "The domain, tag, mounts, task, database image or backup plan changed on return")
    check(separate and names and identities,
          f"Two source environments became {1 + int(separate)} on return. "
          f"Correct names {int(names)}, correct environment IDs {int(identities)}")


@_bounded
def test_PRPJ_02(bench, records):
    """Keep a team setting used directly in a service Compose file when the target parses it again."""
    # PHP ServerTransferExporter.php:634-668 reads variable rows. bootstrap/helpers/parsers.php:
    # 3681-3683,3908-3913 resolves inline references without making rows for them.
    # Go servertransfer/export.go:509-540, compose/parser.go:340.
    placed, raw, stored, bundled, resolved, literal = _transfer(bench, records, r"""
    $render = function ($service) {
        $service->parse();
        $compose = parseDockerComposeYaml($service->fresh()->docker_compose);
        return data_get($compose, 'services.web.environment.SHOP_REGION');
    };
    $saved = fn ($service) => $service->environment_variables()->where('key', 'SHOP_COLOR')
        ->firstOrFail()->getResolvedValueWithServer();
    """, r"""
    foreach (['PRPJ_REGION' => 'west', 'PRPJ_COLOR' => 'blue'] as $key => $value) {
        \App\Models\SharedEnvironmentVariable::create([
            'type' => 'team', 'team_id' => $server->team_id, 'key' => $key, 'value' => $value
        ]);
    }
    $service = \App\Models\Service::create($placement + [
        'environment_id' => $production->id, 'server_id' => $server->id, 'name' => 'shop',
        'docker_compose_raw' => "services:\n  web:\n    image: nginx:1.29.4-alpine\n    environment:\n      SHOP_REGION: '{{team.PRPJ_REGION}}'\n",
    ]);
    $service->environment_variables()->create(['key' => 'SHOP_COLOR', 'value' => '{{team.PRPJ_COLOR}}',
                                               'is_runtime' => true, 'is_preview' => false, 'is_literal' => false]);
    $uuid = $service->uuid;
    if ($render($service->fresh()) !== 'west' || $saved($service) !== 'blue') {
        throw new \RuntimeException();
    }
    $raw = $service->fresh()->docker_compose_raw;
    """, r"""
    $target = \App\Models\Service::whereUuid($uuid)->firstOrFail();
    $keys = collect(data_get($bundle, 'shared_environment_variables.team'))->pluck('key');
    $region = $render($target);
    $checks = [$moved($target), $raw === $target->docker_compose_raw,
               $keys->contains('PRPJ_COLOR') && $saved($target) === 'blue',
               $keys->contains('PRPJ_REGION'), $region === 'west', $region === '{{team.PRPJ_REGION}}'];
    """)
    check(placed and raw, "The imported service is missing or its original Compose text changed")
    check(stored, "The team setting used by a saved service variable did not survive the transfer")
    check(resolved, f"The generated service configuration lost the shop region. "
          f"Team setting exported {int(bundled)}, unresolved reference in Compose {int(literal)}")


@_bounded
def test_PRPJ_03(bench, records):
    """Keep the new backup bucket when a PostgreSQL server transfers back to its original manager."""
    # PHP ServerTransferImporter.php:2052-2055,1817-1843. Go servertransfer/
    # import_credentials.go:147-151,219-229, import_resources.go:414-423,450-460.
    # TransferFinishChecklist.php:482-494 tests access. Both buckets work.
    saved, old = storage._valid_storage(bench)
    new = name()
    check(storage._s3("PUT", "/" + new).status_code == 200, "Could not create the second test bucket")
    check(not storage._keys(old) and not storage._keys(new), "Expected two empty test buckets")
    placed, plan, exported, connection, current = _transfer(bench, (*records, saved, old, new), r"""
    \App\Models\StandalonePostgresql::whereUuid($ids[4])->update($placement);
    $schedule = fn () => $database()->scheduledBackups()->firstOrFail();
    $storage = \App\Models\S3Storage::whereUuid($ids[6])->firstOrFail();
    $job = $schedule();
    $job->fill(['enabled' => true, 'save_s3' => true, 'disable_local_backup' => true]);
    $job->syncS3Storages([$storage->id]);
    $selected = fn () => $schedule()->selectedS3Storages()->sole();
    if ($selected()->bucket !== $ids[7]) { throw new \RuntimeException(); }
    """, r"""
    $storage->update(['bucket' => $ids[8]]);
    $storage->testConnection(shouldSave: true);
    $source = $selected();
    if ($source->bucket !== $ids[8] || !$source->filesystem()->put('before-transfer', 'order')) {
        throw new \RuntimeException();
    }
    $before = $schedule()->frequency;
    """, r"""
    $job = $schedule();
    $target = $selected();
    $target->testConnection(shouldSave: true);
    $connected = $target->is_usable && $target->filesystem()->put('after-transfer', 'order');
    $checks = [$moved($database()),
        $job->enabled && $job->save_s3 && $job->disable_local_backup && $job->frequency === $before,
        data_get(collect($bundle['s3_storages'])->firstWhere('uuid', $ids[6]), 'bucket') === $ids[8],
        $connected, $target->bucket === $ids[8]];
    """)
    bench.step = "Locate the files written through the backup plan's selected storage before and after transfer"
    previous, latest = storage._keys(old), storage._keys(new)
    check(placed and plan and exported and "before-transfer" in latest,
          "The PostgreSQL backup plan, source file or new bucket is missing from the transfer")
    check(connection, "The imported backup destination failed its connection or write check")
    check(current and "after-transfer" in latest and "after-transfer" not in previous,
          f"Backup storage connection passed. Test file in old bucket {int('after-transfer' in previous)}, "
          f"in requested bucket {int('after-transfer' in latest)}")


@_bounded
def test_PRPJ_04(bench, records):
    """Keep the application's current settings or warn about stale shared values on transfer back."""
    # PHP ServerTransferImporter.php:939-947,1087-1099,1112-1116,1155-1167.
    # Go servertransfer/import_server.go:224-235,259-270,292-309.
    # Team collisions have their own explicit warning. This project has only the transferred app.
    placed, limits, new_key, project, environment, stale, warned = _transfer(bench, records, r"""
    $shop = \App\Models\Project::create(['team_id' => $server->team_id, 'name' => 'order-processing']);
    $env = $shop->environments()->where('name', 'production')->firstOrFail();
    \App\Models\Application::whereUuid($ids[3])->update($placement + ['environment_id' => $env->id]);
    $shared = function ($scope, $key, $value) use ($server, $shop, $env) {
        return \App\Models\SharedEnvironmentVariable::create([
            'type' => $scope, 'team_id' => $server->team_id, 'key' => $key, 'value' => $value,
            $scope.'_id' => $scope === 'project' ? $shop->id : $env->id,
        ]);
    };
    $region = $shared('project', 'ORDER_REGION', 'east');
    $mode = $shared('environment', 'ORDER_MODE', 'sandbox');
    $read = function ($key) use ($application) {
        return $application()->environment_variables()->where('key', $key)
            ->firstOrFail()->getResolvedValueWithServer();
    };
    $reference = function ($key, $value) use ($application) {
        $application()->environment_variables()->create([
            'key' => $key, 'value' => $value, 'is_preview' => false, 'is_literal' => false,
            'is_runtime' => true, 'is_buildtime' => false,
        ]);
    };
    $reference('SHOP_REGION', '{{project.ORDER_REGION}}');
    $reference('SHOP_MODE', '{{environment.ORDER_MODE}}');
    if ($read('SHOP_REGION') !== 'east' || $read('SHOP_MODE') !== 'sandbox') {
        throw new \RuntimeException();
    }
    """, r"""
    $region->update(['value' => 'west']);
    $mode->update(['value' => 'live']);
    $shared('environment', 'ORDER_FORMAT', 'csv');
    $reference('SHOP_FORMAT', '{{environment.ORDER_FORMAT}}');
    $application()->update(['limits_cpus' => '2']);
    $limit = $application()->limits_cpus;
    if ((float) $limit !== 2.0 || $read('SHOP_REGION') !== 'west' ||
        $read('SHOP_MODE') !== 'live' || $read('SHOP_FORMAT') !== 'csv') {
        throw new \RuntimeException();
    }
    """, r"""
    $target = $application();
    $warnings = implode(' ', $receipt['warnings']);
    $checks = [$moved($target), $target->limits_cpus == $limit, $read('SHOP_FORMAT') === 'csv',
        $read('SHOP_REGION') === 'west', $read('SHOP_MODE') === 'live',
        $read('SHOP_REGION') === 'east' && $read('SHOP_MODE') === 'sandbox',
        str_contains($warnings, 'ORDER_REGION') && str_contains($warnings, 'ORDER_MODE')];
    """)
    check(placed and limits and new_key, "The application, new CPU limit or newly added shared setting was lost")
    check((project and environment) or warned,
          f"The app kept its new CPU limit and new setting. Current project value {int(project)}, "
          f"current environment value {int(environment)}, both reverted to archive {int(stale)}, "
          "no warning for both settings")
