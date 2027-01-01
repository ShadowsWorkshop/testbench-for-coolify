"""Create the PHP fixtures on the disposable runner before either image change."""
from secrets import token_hex
from urllib.parse import urlencode

from tests.bench import check, docker, name, token
from tests.deployment import DOCKERFILE, encoded
from tests.probes import test_reads as reads
from tests.probes.test_compose_apps import COMPOSE, Repository
from tests.probes.test_config_resources import _link, _project
from tests.probes.test_running_apps import file_storage
from tests.probes.test_running_engines import IMAGES
from tests.probes.test_schedules import _task
from tests.probes.test_variables_scope import _ref, _save
from tests.running import IMAGE, proxy

CHANNELS = "email discord slack telegram pushover ntfy gotify webhook".split()
DATABASES = IMAGES | {"influxdb": "influxdb:2.9-alpine", "sqlite": "peakimages/sqlite:3.55.0-v0.4.0"}
FILE = ' first "line" 🐙\nsecond $line'
VOLUME = "/bench-data"
COMMAND = "echo done >> /bench-data/task-runs"


def php(script):
    lines = docker("exec", "coolify", "php", "artisan", "tinker", "--execute", script).splitlines()
    check("complete" in lines, "PHP fixture did not finish")


def member():
    # Same membership setup as scripts/upgrade-test-support/seed.php.
    php(r'''
        $member = App\Models\User::create(["name"=>"Member", "email"=>"member@example.test",
            "password"=>Illuminate\Support\Facades\Hash::make(bin2hex(random_bytes(24)))]);
        $team = App\Models\Team::findOrFail(0);
        $project = App\Models\Project::where("team_id", 0)->firstOrFail();
        $team->members()->attach($member->id, ["role"=>"member", "access"=>json_encode([
            ["scope"=>"project", "uuid"=>$project->uuid, "levels"=>["read"]]])]);
        $team->forceFill(["show_boarding"=>false])->save();
        echo "complete", PHP_EOL;
    ''')


def history():
    # Duplicate a real completed row in PHP. Preserve the encrypted casts and avoid queueing dummy jobs.
    php(r'''
        $base = App\Models\ApplicationDeploymentQueue::where("status", "finished")->oldest("id")->firstOrFail();
        $row = $base->getAttributes();
        unset($row["id"]);
        $row["logs"] = "[]";
        $now = now();
        Illuminate\Support\Facades\DB::transaction(function() use ($row, $base, $now) {
            $batch = [];
            for ($i = 1; $i <= 1001; $i++) {
                $row["deployment_uuid"] = new_public_id();
                $row["deployment_url"] = str_replace($base->deployment_uuid, $row["deployment_uuid"], (string)$base->deployment_url);
                $row["commit_message"] = "History ".$i." 🐙";
                $row["created_at"] = $row["updated_at"] = $now->copy()->subSeconds($i);
                $batch[] = $row;
                if (count($batch) === 50 || $i === 1001) {
                    Illuminate\Support\Facades\DB::table($base->getTable())->insert($batch);
                    $batch = [];
                }
            }
        });
        echo "complete", PHP_EOL;
    ''')


def prepare(bench, report):
    bench.prepare_server()
    data = reads.Data()
    data.server = bench.server
    reads._projects(bench, data)
    data.where = dict(project_uuid=data.project, environment_uuid=data.production, server_uuid=data.server)
    data.routes, data.markers, data.deployments, data.details = {}, {}, {}, {}
    data.task = data.schedule = data.link = None
    data.secret = token_hex(23)
    data.domain = name() + ".127.0.0.1.sslip.io"
    data.reader = report.run("second token", token, "read")
    report.run("member", member)
    report.run("server settings", bench.api, "PATCH", "servers/" + data.server, 201, {"concurrent_builds": 2})
    report.run("proxy", proxy, bench)
    # The credentials fixture saves a storage without connecting to it. Leave its S3 schedule off.
    data.pg = None
    report.run("keys, S3 and sources", reads._credentials, bench, data)
    for channel in CHANNELS:
        report.run("notification " + channel, bench.api, "PATCH", "notifications/" + channel, 200,
                   {f"deployment_success_{channel}_notifications": True})
    data.other, data.other_env = _project(bench)
    data.link = report.run("coolify.json link", _link, bench, data.other)
    return data


def mounted_file(bench, route, report):
    uuid = file_storage(bench, route, FILE)
    rows = bench.api("GET", route + "/storages")["file_storages"]
    saved = next(row["content"] for row in rows if row["uuid"] == uuid)
    # PHP TrimStrings exempts variable values but trims the content of a file.
    check(saved in (FILE, FILE.strip()), "Unexpected PHP file content")
    if saved != FILE:
        report.line("NOTE PHP trimmed the file on creation")
    return saved.encode()


def variables(bench, data, route, report):
    for scope, key in data.shared.items():
        report.run("shared " + scope, _save, bench, route, "FROM_" + scope.upper(), _ref(scope, key))
    for key, value, flags in (
        ("LOCKED", data.secret, dict(is_shown_once=True)),
        ("LITERAL", '$TEST_MARKER and "quotes" 🐙', dict(is_literal=True)),
        ("LINES", "  first\nsecond  ", dict(is_literal=True, is_multiline=True)),
        ("EMPTY", "", {}),
        ("NULL_VALUE", None, {}),
        ("LONG_VALUE", "x" * 8192, dict(is_buildtime=True, is_runtime=False)),
        ("PREVIEW_VALUE", "live", {}),
        ("PREVIEW_VALUE", "preview", dict(method="PATCH", is_preview=True)),
    ):
        report.run("variable " + key, _save, bench, route, key, value, **flags)
    report.run("tag", bench.api, "POST", route + "/tags", 201, {"tag_name": name()})
    report.run("persistent volume", bench.api, "POST", route + "/storages", 201,
               dict(type="persistent", name="data", mount_path=VOLUME))
    data.file = report.run("create and read file mount", mounted_file, bench, route, report)
    data.task = report.run("scheduled task", _task, bench, route, COMMAND, "0 0 * * *",
                           enabled=False, use_shell=True)


def create(bench, data, label, group, endpoint, **fields):
    row = bench.api("POST", endpoint, 201, data.where | dict(name=name()) | fields)
    route = group + "/" + row["uuid"]
    data.routes[label] = route
    return route


def resources(bench, data, report, git_http, tmp_path):
    for engine, image in DATABASES.items():
        fields = {"sqlite_databases": "migration.db"} if engine == "sqlite" else {}
        report.run("create " + engine, create, bench, data, engine, "databases", "databases/" + engine,
                   image=image, **fields)

    marker = name()
    compose = f"""services:
  web:
    image: {IMAGE}
    environment:
      TEST_MARKER: {marker}
    volumes:
      - files:/data
volumes:
  files:
"""
    data.markers["service"] = data.markers["compose"] = marker
    report.run("own Compose", create, bench, data, "service", "services", "services",
               docker_compose_raw=encoded(compose), instant_deploy=False)
    report.run("template", create, bench, data, "template", "services", "services",
               type="it-tools", instant_deploy=False)

    repo = git_http and report.run("create Git fixture", Repository, git_http, tmp_path / "checkout")
    published = repo and report.run("publish Git fixture", repo.publish, {COMPOSE: compose, "Dockerfile": DOCKERFILE})
    apps = {
        "image": ("dockerimage", dict(docker_registry_image_name=IMAGE.rsplit(":", 1)[0],
                                     docker_registry_image_tag="1", ports_exposes="8080",
                                     health_check_host="127.0.0.1")),
        # FIXTURE_PREFIX is a public Dockerfile ARG, not a BuildKit secret.
        "dockerfile": ("dockerfile", dict(dockerfile=encoded(DOCKERFILE), use_build_secrets=False,
                                          health_check_host="127.0.0.1")),
    }
    if published:
        git = dict(git_repository=repo.url, git_branch="main", is_git_shallow_clone_enabled=False,
                   is_auto_deploy_enabled=False, instant_deploy=False)
        apps["git"] = ("public", git | dict(build_pack="dockerfile", ports_exposes="8080"))
        apps["compose"] = ("public", git | dict(build_pack="dockercompose", docker_compose_location="/" + COMPOSE))
    for label, (kind, fields) in apps.items():
        route = report.run("create " + label, create, bench, data, label, "applications", "applications/" + kind,
                           autogenerate_domain=False, **fields)
        if not route or label == "compose":
            continue
        data.markers[label] = name()
        report.run(label + " marker", _save, bench, route, "TEST_MARKER", data.markers[label])
        if label == "image":
            variables(bench, data, route, report)
        if label == "dockerfile":
            report.run("domains", bench.api, "PATCH", route, 200,
                       dict(domains=f"http://{data.domain}/docs,http://www.{data.domain}/docs",
                            redirect="non-www", is_force_https_enabled=False, is_stripprefix_enabled=True))
            report.run("build variable", _save, bench, route, "FIXTURE_PREFIX", "built-",
                       is_runtime=False, is_buildtime=True)
            data.markers[label] = "built-" + data.markers[label]
    report.run("second destination", reads._destination, bench, data)
    # Keep the PHP identifiers even if an item disappears from a list after the upgrade.
    for group in ("security/keys", "destinations"):
        rows = report.run("list " + group, bench.api, "GET", group)
        for index, item in enumerate(reads._rows(rows, "data"), 1):
            if item.get("uuid"):
                data.details[f"{group}/item[{index}]"] = group + "/" + item["uuid"]
    for label in ("service", "template"):
        if route := data.routes.get(label):
            for group in ("applications", "databases"):
                rows = report.run(label + " parts", bench.api, "GET", route + "/" + group)
                for index, part in enumerate(reads._rows(rows, group), 1):
                    key = f"{label}/{group}[{index}]"
                    data.details[key] = route + "/" + group + "/" + part["uuid"]
                    query = urlencode({"lines": 5, "sub_service_name": part["name"]})
                    data.details[key + "/logs"] = route + "/logs?" + query
    for group, failures in data.failed.items():
        for failure in failures:
            report.fail(group + " " + failure)
