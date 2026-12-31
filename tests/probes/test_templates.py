"""One-click template probes and source review for v4.8.0-rc.2.

| PRTP | Behavior | Source to inspect | Promise | Expected |
| --- | --- | --- | --- | --- |
| 01 | 9router–diun | ServicesController.php:629 | Listed types create services | Unsure: some shipped templates may fail creation checks |
| 02 | docker-registry–github-runner | parsers.php:3089 | Each template part survives parsing | Unsure: copied URL declarations affect part ownership |
| 03 | gitlab–livekit | parsers.php:3051 | Generated variables resolve | Unsure: references outside environment values may be missed |
| 04 | lobe-chat–opensearch | parsers.php:3157 | Port declarations route to the template port | Unsure: URL and port metadata are saved separately |
| 05 | openwa–snipe-it | parsers.php:3195 | Port-specific generated variables receive values | Unsure: both URL forms must survive normalization |
| 06 | soju–zipline | ServicesController.php:638 | Generated Compose is valid and declares named volumes | Unsure: validation precedes generation |
| 07 | IT Tools page and health | templates/compose/it-tools.yaml:17 | Template HTTP health check | Unsure: curl must exist in the image |
| 08 | File Browser page | templates/compose/filebrowser.yaml:20 | Template exposes an HTTP app on port 80 | Unsure: the empty database bind file must initialize |
| 09 | ntfy page and health | templates/compose/ntfy.yaml:45 | Template URL and health endpoint | Unsure: wget flags and JSON match are image-dependent |
| 10 | Bento PDF page and health | templates/compose/bento-pdf.yaml:14 | Template HTTP endpoint on port 8080 | Unsure: wget spider must work on the root route |
| 11 | Linkding login and health | templates/compose/linkding.yaml:19 | Template URL routes to Linkding | Unsure: bash TCP health test must work in the image |
| 12 | Dozzle page and health | templates/compose/dozzle.yaml:16 | Template exposes the Dozzle dashboard | Pass |

Catalog is the bundled API snapshot, excluding source files it does not
publish. Where proxy labels are absent, matching domains and port-specific
URL variables confirm the advertised endpoint. Proxy traffic and other
templates' runtime behavior remain unverified. No security findings.
The runtime tests have not run.
"""

import base64
import ipaddress
import json
import os
import re
import subprocess
import tempfile
from urllib.parse import urljoin, urlsplit

import httpx

from ..bench import CheckFailed, check, name, wait
from ..running import host, inspect, running


# v4.8.0-rc.2 templates/service-templates-latest.json, alphabetically.
# Each line gives the type, then part names and any declared HTTP target ports.
CATALOG = """
9router 9router:20128
activepieces activepieces postgres redis
actualbudget actual_server:5006
affine affine:3010 affine_migration redis postgres
airbyte db rustfs rustfs-init temporal k3s docker-dns k3s-bootstrap dataplane-credentials bootloader server:8001 manifest-server workload-api-server worker cron workload-launcher
alexandrie frontend:8200 backend:8201 mysql rustfs:9000
altcha altcha:8080
anythingllm anything-llm:3001
appflowy nginx appflowy_web appflowy_cloud gotrue admin_frontend ai appflowy_worker appflowy_search minio postgres redis
apprise-api apprise-api:8000
appsmith appsmith
appwrite appwrite appwrite-realtime appwrite-console:3000 appwrite-worker appwrite-task-scheduler appwrite-task-maintenance appwrite-task-interval appwrite-geo appwrite-browser appwrite-exiftool openruntimes-executor orchestrator appwrite-postgresql appwrite-redis appwrite-clickhouse
argilla argilla:6900 worker postgres redis elasticsearch
audiobookshelf audiobookshelf:80
authentik authentik-server:9000 authentik-worker postgresql
autobase autobase:80 autobase-db autobase-api dbdesk-studio
babybuddy babybuddy
backrest backrest:9898
bento-pdf bento-pdf:8080
beszel beszel:8090 beszel-agent
beszel-agent beszel-agent
bitcoin-core bitcoin-core
bluesky-pds pds:3000
bookstack bookstack:80 mariadb
browserless browserless:3000
budibase app-service worker-service minio-service proxy-service:10000 couchdb-service redis-service
bugsink postgres web:8000
bulwark bulwark:3000
buzz buzz:3000 postgres redis minio minio-init
calibre-web calibre-web:8083
calibre-web-automated-book-downloader calibre-web-automated:8083 calibre-web-downloader:8084
cap cap-web:3000 cap-db
cap-captcha cap:3000 valkey
castopod castopod:8080 mariadb redis
celld celld:8080
changedetection changedetection:5000 browser-sockpuppet-chrome
chatwoot chatwoot:3000 sidekiq postgres redis
checkmate checkmate:52345 mongodb
chibisafe chibisafe chibisafe-server caddy:80
chroma chromadb:8000
classicpress-with-mariadb classicpress mariadb
classicpress-with-mysql classicpress mysql
classicpress-without-database classicpress
classroomio postgres redis storage:9000 storage-init api dashboard:3082 jobs
cloudbeaver cloudbeaver:8978
cloudflare-ddns cloudflare-ddns
cloudflared cloudflared
cloudreve cloudreve:5212 postgres redis
cockpit cockpit:80
code-server code-server:8443
codimd codimd:3000 postgres
convertx convertx
convex backend:3210,3211 dashboard:6791
cryptgeon app:8000 redis
cyberchef cyberchef:8080
dashy dashy:8080
databasus databasus:4005
dbx dbx:4224
deno-kv denokv:4512
dify init_permissions api worker worker_beat web db redis sandbox plugin_daemon agent_backend local_sandbox agent_ssrf_proxy ssrf_proxy nginx:80 weaviate
directus directus:8055
directus-with-postgresql directus:8055 postgresql redis
diun diun
docker-registry registry:5000
docling docling-serve:5001
docmost docmost:3000 postgresql redis
documenso documenso:3000 database
docuseal docuseal:3000
docuseal-with-postgres docuseal:3000 postgresql
dograh postgres redis minio:9000 api:8000 coturn ui:3010
dokuwiki dokuwiki
dolibarr dolibarr:80 mariadb
dozzle dozzle:8080
dozzle-with-auth dozzle:8080 dozzle-users
drizzle-gateway drizzle-gateway:4983
drupal-with-postgresql drupal postgres
duplicati duplicati:8200
easyappointments easyappointments:80 mysql
elasticsearch elasticsearch:9200
elasticsearch-with-kibana elasticsearch kibana:5601 kibana-token-generator
electricsql electric:3000
emby emby:8096
embystat embystat:6555
emqx-enterprise emqx:18083
engram engram:8080 postgresql
ente-photos museum:8080 web:3000 albums:3002 postgres
ente-photos-with-s3 museum:8080 web:3000 albums:3002 postgres minio minio-init
esphome esphome:6052
espocrm espocrm espocrm-daemon espocrm-websocket:8080 espocrm-db
evolution-api api:8080 redis postgres
excalidraw excalidraw:80
executor executor:4788
faraday postgresql redis faraday:5985
fider fider:3000 database
filebrowser filebrowser:80
fileflows fileflows:5000
firefly firefly:8080 mysql cron
firefox firefox:5800
fizzy fizzy:80
flipt flipt:8080
flowise flowise:3001
flowise-with-databases flowise:3001 pg-record-manager redis-cache qdrant:6333
forgejo forgejo:3000
forgejo-with-mariadb forgejo:3000 mariadb
forgejo-with-mysql forgejo:3000 mysql
forgejo-with-postgresql forgejo:3000 postgresql
forgejo-with-runner forgejo:3000 docker-in-docker runner-register runner
forgejo-with-runner-with-mariadb forgejo:3000 mariadb docker-in-docker runner-register runner
forgejo-with-runner-with-mysql forgejo:3000 mysql docker-in-docker runner-register runner
forgejo-with-runner-with-postgresql forgejo:3000 postgresql docker-in-docker runner-register runner
formbricks formbricks:3000 formbricks-migrate authzed-initialize hub-migrate hub hub-worker cube postgresql authzed-db-bootstrap spicedb-migrate spicedb valkey minio minio-init
foundryvtt foundryvtt:30000
freescout freescout:80 mariadb
freshrss freshrss:80
freshrss-with-mariadb freshrss:80 freshrss-db
freshrss-with-mysql freshrss:80 freshrss-db
freshrss-with-postgresql freshrss:80 freshrss-db
garage garage
getoutline outline:3000 redis postgres
ghost ghost:2368 mysql
gitea gitea:3000
gitea-runner runner
gitea-with-mariadb gitea:3000 mariadb
gitea-with-mysql gitea:3000 mysql
gitea-with-postgresql gitea:3000 postgresql
github-runner runner
gitlab gitlab:80
glance glance:8080
glances glances:61208
glitchtip postgres redis web:8000
glpi glpi:80 glpi-db
goatcounter goatcounter:8080
gotenberg gotenberg:3000
gotify gotify:80
gowa gowa:3000
grafana grafana:3000
grafana-with-postgresql grafana:3000 postgresql
gramps-web grampsweb:5000 grampsweb_celery grampsweb_redis
grimmory grimmory:80 mariadb
grist grist:8484 postgres redis
grocy grocy
hatchet hatchet-dashboard:80 hatchet-engine postgres rabbitmq:15672 migration setup-config
healthchecks healthchecks:8000
heimdall heimdall
hermes-agent hermes-agent:9119
hermes-agent-with-webui hermes-agent hermes-webui:8787
heyform heyform:9157 mongo keydb
hi-events hi-events:80 postgres redis
homarr homarr:7575
home-assistant homeassistant:8123
homebox homebox:7745
homepage homepage:3000
honcho api:8000 deriver database redis
hoppscotch backend:80 hoppscotch-db db-migration
imgcompress imgcompress:5000
immich immich:2283 immich-machine-learning redis database
infisical backend:8080 redis db
influxdb influxdb:8086
inngest inngest:8288 postgres redis
invoice-ninja invoice-ninja mariadb redis
it-tools it-tools:80
jean jean:3456
jellyfin jellyfin:8096
jenkins jenkins:8080
jitsi jitsi-web:8000 prosody jicofo jvb
joomla-with-mariadb joomla mariadb
joplin postgres joplin:22300
jupyter-notebook-python jupyter-notebook-python:8888
karakeep web chrome meilisearch
keycloak keycloak:8080
keycloak-with-postgres keycloak:8080 postgres
kimai mysql kimai:8001
kuzzle redis elasticsearch kuzzle:7512
labelstudio labelstudio:8080 postgres
langflow langflow:7860 postgres
langfuse langfuse:3000 langfuse-worker postgres redis clickhouse
leantime leantime:8080 mysql redis
librechat librechat:3080 mongodb meilisearch vectordb rag-api
libreoffice libreoffice:3000
librespeed librespeed:82
libretranslate libretranslate:5000
lidarr lidarr:8686
limesurvey limesurvey:80 mariadb redis
linkding linkding:9090
linkding-plus linkding-plus:9090
linkwarden linkwarden:3000 postgresql meilisearch
listmonk listmonk:9000 listmonk-initial-database-setup postgres
litellm litellm:4000 postgres redis
livekit livekit:7880 redis
lobe-chat lobe-chat:3210 postgresql redis rustfs:9000 rustfs-init
logto logto postgres
lowcoder lowcoder:3000
mage-ai mage-ai:6789
mailpit mailpit:8025
marimo marimo:8080
martin martin:3000 postgresql
matrix-synapse-with-postgresql synapse:8008 postgres
matrix-synapse-with-sqlite synapse:8008
mattermost mattermost:8065 postgres
mcphub mcphub:3000 postgres
mealie mealie:9000
mediawiki mediawiki:80
meilisearch meilisearch:7700
memos memos:5230
metabase metabase:3000 postgresql
metamcp app:12008 postgres
metube metube:8081
mindsdb mindsdb:47334,47335 postgresql
minecraft mc
miniflux miniflux postgres
mixpost mixpost mysql redis
monica monica:80 monica-cron mariadb
mosquitto mosquitto:1883
n8n n8n:5678 task-runners
n8n-with-postgres-and-worker n8n:5678 n8n-worker postgresql redis task-runners
n8n-with-postgres-worker-and-ai-assistant n8n:5678 n8n-worker postgresql redis task-runners sandbox-certs sandbox-api sandbox-runner-1 searxng
n8n-with-postgresql n8n:5678 task-runners postgresql
navidrome navidrome:4533
neon-ws-proxy neon-proxy:2112 postgres
netbird netbird-dashboard:80 netbird-init netbird-server
netbird-client netbird-client
netbird-proxy netbird-proxy
newapi new-api:3000 postgresql redis
newt-pangolin newt
next-image-transformation next-image-transformation:3000 imgproxy
nextcloud nextcloud:80
nextcloud-with-mariadb nextcloud:80 nextcloud-db redis
nextcloud-with-mysql nextcloud:80 nextcloud-db redis
nextcloud-with-postgres nextcloud:80 nextcloud-db redis
nexus nexus:8081
nexus-arm nexus:8081
nitropage nitropage:3000
nitropage-with-postgresql nitropage:3000 postgresql
nocobase nocobase:13000 postgres
nocodb nocodb:8080
nodebb nodebb:4567 postgres
notifuse notifuse:8080 postgres
ntfy ntfy:80
obsidian obsidian:3000
obsidian-livesync couchdb:5984
odoo odoo:8069 postgresql
ollama-with-open-webui ollama-api open-webui:8080
once-campfire campfire:80
onedev onedev:6610 postgres
onetimesecret onetimesecret:3000 redis
open-archiver open-archiver:3000 postgres valkey meilisearch
open-webui open-webui:8080
openclaw openclaw:8080 browser
opencode opencode:4096
openobserve openobserve:5080
openpanel openpanel-dashboard:3000 openpanel-api openpanel-worker postgres redis clickhouse
opensearch opensearch:9200
openwa openwa:2785
openwa-with-postgresql-and-redis openwa:2785 postgresql openwa-redis
opnform opnform-api api-worker api-scheduler opnform-ui postgresql redis nginx
orbit orbit:8080
organizr organizr:80
overseerr overseerr:5055
owlee owlee:8080
pairdrop pairdrop:3000
palworld palworld
paperless redis paperless:8000
passbolt passbolt mariadb
paymenter paymenter mariadb redis
peertube peertube:9000 postgres redis postfix
penpot frontend:8080 penpot-backend penpot-exporter mailpit:8025 postgres penpot-valkey
penpot-with-s3 frontend:8080 penpot-backend penpot-exporter minio minio-init postgres penpot-valkey mailpit:8025
pgadmin pgadmin
pgbackweb pgbackweb:8085 postgres
phpmyadmin phpmyadmin
pi-hole pihole:80
plane proxy web space admin live api worker beat-worker migrator plane-db plane-redis plane-mq plane-minio
plex plex:32400
plunk plunk:3000 plunk-api:8080 postgresql redis
pocket-id pocket-id:1411
pocket-id-with-postgresql pocket-id:1411 postgresql
pocketbase pocketbase:8080
portabase portabase:80 postgres
portainer portainer:9000
postiz postiz:5000 postgres temporal temporal-elasticsearch redis
prefect prefect:4200 postgresql agent
privatebin privatebin:8080
prowlarr prowlarr:9696
proxyscotch proxyscotch:9159
pterodactyl-panel mariadb redis pterodactyl:80
pterodactyl-with-wings mariadb redis pterodactyl:80 wings:8443
pydio-cells cells:8080 mariadb
qbittorrent qbit vuetorrent-backend:8080
qdrant qdrant:6333
rabbitmq rabbitmq:15672
radarr radarr:7878
rallly rallly_db rallly:3000
reactive-resume reactive-resume:3000 postgres
readeck readeck
redis-insight redisinsight:5540
redlib redlib:8080
redmine redmine:3000 postgresql
rivet-engine rivet-engine:6420
rocketchat rocketchat:3000 mongodb
rybbit rybbit_backend:3001 rybbit:3002 rybbit_postgres rybbit_redis rybbit_clickhouse
ryot ryot:8000 postgresql
satisfactory satisfactory-server
seafile seafile:80 seadoc:80 mariadb memcached
searxng searxng:8080 valkey
seaweedfs seaweedfs-master:8333 seaweedfs-admin:23646
sequin sequin:7376 postgres redis
sessy sessy:80
sftpgo sftpgo:8080 postgresql
shlink shlink:8080 shlink-web:8080
signoz init-clickhouse zookeeper clickhouse signoz:8080 telemetrystore-migrator otel-collector:4318
silverbullet silverbullet:3000
simstudio simstudio gateway:3000 realtime redis migrations cron db
siyuan siyuan:6806
slash slash:5231
snipe-it app:80 mariadb
soju soju gamja:80
soketi soketi:6001
solidtime solidtime:8000 scheduler queue keygen database gotenberg
sonarr sonarr:8989
spacebot spacebot:19898
sparkyfitness sparkyfitness-frontend:80 sparkyfitness-server sparkyfitness-db
stalwart stalwart:8080
statusnook statusnook:8000
stirling-pdf stirling-pdf:8080
strapi strapi:1337 postgresql
supabase supabase-envoy:8000 supabase-studio supabase-db supabase-analytics supabase-vector supabase-rest supabase-auth realtime-dev supabase-minio minio-createbucket supabase-storage imgproxy supabase-meta supabase-edge-functions supabase-supavisor
superplane init db rabbitmq app:8000 fleet-token fleet-manager
superset-with-postgresql superset:8088 postgres redis
supertokens-with-mysql supertokens:3567 mysql
supertokens-with-postgresql supertokens:3567 postgres
sure web:3000 worker postgresql valkey
surrealdb surrealdb:8000
swetrix nginx-proxy:80 swetrix swetrix-api redis clickhouse
syncthing syncthing:8384
tailscale-client tailscale-client nginx
teable teable:3000 teable-db teable-cache
termix termix:8080
terraria-server terraria-server
tolgee tolgee:8080 postgresql
traccar traccar:8082,5159 postgres
trailbase trailbase:4000
transmission transmission:9091
trek trek:3000
trigger trigger:3000 supervisor docker-proxy postgresql redis clickhouse
triliumnext triliumnext:8080
twenty twenty:3000 worker postgres redis
typesense typesense:8108
umami umami:3000 postgresql
unleash-with-postgresql unleash:4242 postgres
unleash-without-database unleash:4242
unstructured unstructured:8000
uptime-kuma uptime-kuma:3001
uptime-kuma-with-mariadb uptime-kuma:3001 mariadb
uptime-kuma-with-mysql uptime-kuma:3001 mysql
usesend postgres redis usesend:3000
vault vault:8200
vaultwarden vaultwarden
vert vert:80
vikunja vikunja init
vikunja-with-postgresql vikunja postgresql init
wakapi wakapi:3000 postgres
weaviate weaviate:8080
web-check web-check:3000
weblate weblate:8080 postgresql redis
whoogle whoogle:5000
wikijs wikijs:3000 postgres
windmill db windmill-server:8000 windmill-worker-1 windmill-worker-2 windmill-worker-3 windmill-worker-native lsp
wings wings:8443
wireguard-easy wg-easy:51821
wordpress-with-mariadb wordpress mariadb
wordpress-with-mysql wordpress mysql
wordpress-with-openlitespeed openlitespeed:80 wordpress-init mariadb
wordpress-without-database wordpress
yamtrack yamtrack:8000 redis
yamtrack-with-postgresql yamtrack:8000 postgres redis
zammad zammad-backup zammad-elasticsearch zammad-init zammad-memcached zammad:8080 zammad-postgresql zammad-railsserver zammad-redis zammad-scheduler zammad-websocket
zero zero:4848 postgres
zipline zipline:3000 postgres
""".strip().splitlines()

GENERATOR = r"SERVICE_(?:PASSWORD|USER|BASE64|FQDN|URL)[A-Za-z0-9_]*"
GENERATOR_KEY = re.compile(r"\b" + GENERATOR + r"\b")
GENERATOR_REFERENCE = re.compile(r"\$\{?(" + GENERATOR + r")\b")
SERVICE_REFERENCE = re.compile(r"\$\{?SERVICE_[A-Za-z0-9_]+\b")


def location(bench):
    server = host(bench)
    project = bench.project()
    return dict(project_uuid=project, environment_name="production", server_uuid=server)


def create(bench, target, template):
    bench.step = "Create the stopped template service"
    reply = bench.api("POST", "services", 201,
                      target | dict(name=name(), type=template, instant_deploy=False))
    check(isinstance(reply, dict) and reply.get("uuid"), "Template creation returned no service UUID")
    return "services/" + reply["uuid"]


def read(bench, route):
    bench.step = "Read the generated template service"
    row = bench.api("GET", route)
    check(isinstance(row, dict), "The service API returned an invalid object")
    return row


def parts(row):
    return {entry["name"]: entry for field in ("applications", "databases")
            for entry in row.get(field) or []}


def compose_text(value):
    if not isinstance(value, str) or not value.strip():
        return ""
    if re.fullmatch(r"[A-Za-z0-9+/=]+", value):
        try:
            return base64.b64decode(value, validate=True).decode()
        except (ValueError, UnicodeError):
            return ""
    return value


def compose_config(text, env):
    """Normalize Compose without reading service env files or starting containers."""
    magic = {key: value for key, value in env.items() if re.fullmatch(r"SERVICE_[A-Za-z0-9_]+", key)}
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as dotenv:
        for key, value in env.items():
            if key not in magic and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                escaped = value.replace("'", "\\'")
                dotenv.write(f"{key}='{escaped}'\n")
        dotenv.flush()
        result = subprocess.run(
            ["docker", "compose", "--env-file", dotenv.name, "--project-name", "prtp", "-f", "-",
             "config", "--no-env-resolution", "--format", "json"],
            input=text, capture_output=True, text=True, timeout=30,
            env={"PATH": os.environ.get("PATH", os.defpath)} | magic,
        )
    if result.returncode:
        error = result.stderr.lower()  # Never print it, it can hold values.
        for text in ("unknown flag", "env file", "no such file", "invalid interpolation", "required variable",
                     "invalid reference", "undefined network", "undefined volume", "undefined service",
                     "additional properties", "must be a", "invalid proto", "unexpected character", "yaml"):
            if text in error:
                return text
        return "another reason"
    return json.loads(result.stdout)


def strings(value):
    """Read values only: an environment key itself can legally start with SERVICE_."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from strings(item)


def port_url(value):
    try:
        url = urlsplit(value)
        return url if url.hostname else None
    except ValueError:
        return None


def domain_ports(row, config, env):
    domains = [url for domain in (row.get("fqdn") or "").split(",")
               if (url := port_url(domain.strip())) is not None]
    if not domains:
        return set()
    labels = config.get("labels") or {}
    routed = {int(value) for key, value in labels.items()
              if key.endswith(".loadbalancer.server.port") and str(value).isdigit()}
    if routed:
        return routed
    result = set()
    for url in domains:
        try:
            if url.port is not None:
                result.add(url.port)
        except ValueError:
            continue
    hosts = {url.hostname for url in domains}
    for key, value in env.items():
        match = re.fullmatch(r"SERVICE_URL_.+_(\d+)", key)
        url = port_url(value) if match else None
        if url and url.hostname in hosts:
            try:
                if url.port == int(match[1]):
                    result.add(url.port)
            except ValueError:
                continue
    return result


def template_issues(bench, target, template, expected):
    try:
        route = create(bench, target, template)
    except CheckFailed as error:
        return [f"creation failed, {error}"]  # Only the route, status codes and field names.
    except (httpx.TransportError, KeyError, TypeError, ValueError):
        return ["creation failed without a valid answer"]
    try:
        row = read(bench, route)
        actual = parts(row)
    except (CheckFailed, httpx.TransportError, KeyError, TypeError, ValueError):
        return ["service read failed"]

    issues = []
    if set(expected) != set(actual):
        issues.append("API parts differ from the template")
    if str(row.get("status", "")).startswith("running"):
        issues.append("service started without a start request")
    raw = compose_text(row.get("docker_compose_raw"))
    generated = compose_text(row.get("docker_compose"))
    if not raw:
        issues.append("source Compose is missing from the service")
    if not generated:
        issues.append("generated Compose is missing from the service")

    bench.step = "Check that the template generated its variables"
    env = {}
    try:
        rows = bench.api("GET", route + "/envs")
        if not isinstance(rows, list) or any(not isinstance(item, dict) for item in rows):
            raise ValueError("Invalid environment list")
        env = {item["key"]: item["value"] for item in rows
               if isinstance(item.get("value"), str)}
    except (CheckFailed, httpx.TransportError, KeyError, TypeError, ValueError):
        issues.append("variable read failed")
    required = set(GENERATOR_KEY.findall(raw))
    required.update(GENERATOR_REFERENCE.findall(generated))
    if any(not env.get(key, "").strip() or SERVICE_REFERENCE.search(env[key])
           or GENERATOR_KEY.fullmatch(env[key]) for key in required):
        issues.append("generated variable has no usable value")

    if not generated:
        return issues
    bench.step = "Validate generated Compose, mounts and domain ports"
    try:
        config = compose_config(generated, env)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        config = None
    if not isinstance(config, dict):
        issues.append(f"Docker Compose rejected the generated file ({config})")
        return issues

    services = config.get("services") or {}
    if set(expected) != set(services):
        issues.append("Compose parts differ from the template")
    if any(SERVICE_REFERENCE.search(value) or GENERATOR_KEY.fullmatch(value)
           for value in strings(config)):
        issues.append("Compose contains an unresolved SERVICE reference")
    volumes = config.get("volumes") or {}
    if any(mount.get("type") == "volume" and mount.get("source") and mount["source"] not in volumes
           for service in services.values() for mount in service.get("volumes") or []):
        issues.append("Compose uses an undeclared named volume")
    if any(ports and not ports <= domain_ports(actual.get(part, {}), services.get(part, {}), env)
           for part, ports in expected.items()):
        issues.append("domain target port differs from the template")
    return issues


def audit(bench, batch):
    target = location(bench)
    failures = []
    start = len(CATALOG) * batch // 6
    end = len(CATALOG) * (batch + 1) // 6
    for line in CATALOG[start:end]:
        template, *entries = line.split()
        expected = {}
        for entry in entries:
            part, _, ports = entry.partition(":")
            expected[part] = {int(port) for port in ports.split(",")} if ports else set()
        failures.extend(f"{template}: {issue}"
                        for issue in template_issues(bench, target, template, expected))
    bench.step = "Report template validation failures"
    check(not failures, "\n".join(failures))


def test_PRTP_01(bench):
    """Validate the first alphabetical batch of one-click templates."""
    audit(bench, 0)


def test_PRTP_02(bench):
    """Validate the second alphabetical batch of one-click templates."""
    audit(bench, 1)


def test_PRTP_03(bench):
    """Validate the third alphabetical batch of one-click templates."""
    audit(bench, 2)


def test_PRTP_04(bench):
    """Validate the fourth alphabetical batch of one-click templates."""
    audit(bench, 3)


def test_PRTP_05(bench):
    """Validate the fifth alphabetical batch of one-click templates."""
    audit(bench, 4)


def test_PRTP_06(bench):
    """Validate the last alphabetical batch of one-click templates."""
    audit(bench, 5)


def wait_page(bench, address, port):
    bench.step = "Read the main web page from the template container"
    base = f"http://{address}:{port}/"

    def page():
        url = base
        for _ in range(5):
            try:
                reply = httpx.get(url, timeout=3, trust_env=False, follow_redirects=False)
            except httpx.TransportError:
                return None
            if reply.status_code in (301, 302, 303, 307, 308):
                location = reply.headers.get("location")
                check(location, "The web page redirected without a location")
                url = urljoin(url, location)
                check(urlsplit(url).netloc == urlsplit(base).netloc and urlsplit(url).scheme == "http",
                      "The web page redirected away from the test container")
                continue
            return reply if reply.status_code < 500 else None
        check(False, "The template web page kept redirecting")

    reply = wait(page, "an HTTP reply from the main page", 60)
    check(reply.status_code == 200, f"Expected HTTP 200 from the main page, got {reply.status_code}")
    check("text/html" in reply.headers.get("content-type", "") and reply.content,
          "The template did not serve an HTML page")


def web_template(bench, template, part, port, image, *, healthcheck=True):
    route = create(bench, location(bench), template)
    item = parts(read(bench, route)).get(part)
    check(item is not None, "The template is missing its web application")
    check(str(item.get("image", "")).removeprefix("docker.io/") == image,
          "The catalog does not have the expected pinned image")
    bench.step = "Start the template service"
    start = bench.api("POST", route + "/start", 200, {})
    if activity := start.get("activity_id"):
        bench.step = "Wait for the template start request to finish"

        def started():
            state = bench.api("GET", f"{route}/activities/{activity}")["status"]
            check(state in ("queued", "in_progress", "finished"), "The template start request failed")
            return state == "finished"

        wait(started, "template start completion", 150)
    uuid = route.split("/")[1]
    container_name = f"{part}-{uuid}"
    container = running(bench, container_name)
    bench.step = "Find the web container on the service network"
    address = (container["NetworkSettings"]["Networks"].get(uuid) or {}).get("IPAddress")
    check(address, "The web container has no service-network address")
    wait_page(bench, ipaddress.IPv4Address(address), port)
    if healthcheck:
        bench.step = "Check that the template health check reached the running container"
        test = (container["Config"].get("Healthcheck") or {}).get("Test")
        check(test and test[0] != "NONE", "The running container has no template health check")
        bench.step = "Wait for the template's Docker health check"

        def healthy():
            row = inspect(container_name)
            return row and row["State"].get("Health", {}).get("Status") == "healthy"

        wait(healthy, "a passing template health check", 90)
    bench.step = "Wait for Coolify to report the template is running"
    wait(lambda: str(bench.api("GET", route).get("status")).startswith("running"),
         "running service status", 90)


def test_PRTP_07(bench):
    """Serve the IT Tools page and pass its HTTP health check."""
    web_template(bench, "it-tools", "it-tools", 80, "corentinth/it-tools:2024.10.22-7ca5933")


def test_PRTP_08(bench):
    """Open File Browser after the template initializes its database mount."""
    web_template(bench, "filebrowser", "filebrowser", 80, "filebrowser/filebrowser:v2.63.23", healthcheck=False)


def test_PRTP_09(bench):
    """Serve the ntfy web app and pass its JSON health check."""
    web_template(bench, "ntfy", "ntfy", 80, "binwiederhier/ntfy:v2.38.0")


def test_PRTP_10(bench):
    """Serve Bento PDF on the port in its template health check."""
    web_template(bench, "bento-pdf", "bento-pdf", 8080, "ghcr.io/alam00000/bentopdf:v2.8.11")


def test_PRTP_11(bench):
    """Open the Linkding login page and pass the template TCP health check."""
    web_template(bench, "linkding", "linkding", 9090, "sissbruecker/linkding:1.47.0")


def test_PRTP_12(bench):
    """Open the Dozzle dashboard and pass its native health check."""
    web_template(bench, "dozzle", "dozzle", 8080, "amir20/dozzle:v11.4.3")
