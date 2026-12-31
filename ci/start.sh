#!/usr/bin/env bash
# Disposable, GitHub-hosted runners only. Never use an existing Coolify host.
set -euo pipefail
if [[ ${GITHUB_ACTIONS:-} != true || ${RUNNER_ENVIRONMENT:-} != github-hosted ]]; then
  echo "This setup requires a disposable GitHub-hosted runner." >&2
  exit 1
fi
[[ $DIGEST =~ ^sha256:[a-f0-9]{64}$ && ! -e /data/coolify ]]
case "$DATABASE" in
  postgres) connection=pgsql; database=coolify ;;
  sqlite) connection=sqlite; database=/var/www/html/storage/app/sqlite/coolify.sqlite ;;
  *) exit 1 ;;
esac
base=/data/coolify
docker network create --attachable coolify >/dev/null
sudo mkdir -p "$base"/{source,ssh/keys,ssh/mux,applications,databases,services,backups,images,proxy,sqlite}

# Only the job's private Docker network can use this newly generated key.
key=$base/ssh/keys/id.root@host.docker.internal
sudo ssh-keygen -q -t ed25519 -N '' -C testbench -f "$key"
subnet=$(docker network inspect coolify -f '{{(index .IPAM.Config 0).Subnet}}')
sudo install -d -m 700 /root/.ssh
printf '\nfrom="%s",restrict %s\n' "$subnet" "$(sudo cat "$key.pub")" |
  sudo tee -a /root/.ssh/authorized_keys >/dev/null
sudo chmod 600 /root/.ssh/authorized_keys
sudo systemctl start ssh

secret() { openssl rand -hex 24; }
password="Aa1-$(secret)!"
echo "::add-mask::$password"
echo "BENCH_PASSWORD=$password" >> "$GITHUB_ENV"
sudo install -m 600 /dev/null "$base/source/.env"
sudo tee "$base/source/.env" >/dev/null <<EOF
APP_ENV=production
APP_NAME=Coolify
APP_ID=$(secret)
APP_KEY=base64:$(openssl rand -base64 32)
DB_CONNECTION=$connection
DB_DATABASE=$database
DB_USERNAME=coolify
DB_PASSWORD=$(secret)
REDIS_PASSWORD=$(secret)
PUSHER_APP_ID=$(secret)
PUSHER_APP_KEY=$(secret)
PUSHER_APP_SECRET=$(secret)
PUSHER_BACKEND_PORT=6001
ROOT_USERNAME=Testbench
ROOT_USER_EMAIL=bench@example.com
ROOT_USER_PASSWORD=$password
AUTOUPDATE=false
REGISTRY_URL=ghcr.io
EOF
if [[ "$CLUSTER" == fuzz ]]; then
  # Generated edits each require multiple read-backs. Keep the budget finite even in full runs.
  echo 'API_RATE_LIMIT=2000' | sudo tee -a "$base/source/.env" >/dev/null
fi
sudo chown -R 9999:root "$base"
sudo chmod 600 "$key" "$base/source/.env"
compose() {
  sudo env DIGEST="$DIGEST" docker compose --env-file "$base/source/.env" \
    -f ci/compose.yml --profile "$DATABASE" up -d --wait --wait-timeout 240 "$@"
}
if [[ "$DATABASE" == postgres ]]; then
  compose postgres redis
fi
compose coolify
[[ $(docker inspect coolify -f '{{.Config.Image}}') == "ghcr.io/coollabsio/coolify@$DIGEST" ]]
[[ $(docker exec coolify printenv DB_CONNECTION) == "$connection" ]]
if [[ "$DATABASE" == sqlite ]]; then
  docker exec coolify test -s "$database"
  if docker ps -a --format '{{.Names}}' | grep -Ex 'coolify-db|coolify-redis'; then exit 1; fi
fi
if [[ "$CLUSTER" == deployment || "$CLUSTER" == applications || "$CLUSTER" == lifecycle ||
      " $CASES " =~ " GO-0"[1245]" " || " $CASES " =~ " FZ-"(0[689]|10)" " ]]; then
  docker run -d --name fixture-registry -p 127.0.0.1:5000:5000 registry:2.8.3
  docker build -t localhost:5000/testbench:1 fixtures
  docker push localhost:5000/testbench:1
  if [[ " $CASES " == *" APP-05 "* ]]; then
    docker build --build-arg FIXTURE_PREFIX=v2- -t localhost:5000/testbench:2 fixtures
    docker push localhost:5000/testbench:2
  fi
fi
