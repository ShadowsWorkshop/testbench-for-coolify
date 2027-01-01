#!/usr/bin/env bash
# Independent setup tasks share the runner. Join all three before starting pytest.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
mkdir results
date +%s > results/start

install_tools() {
  # Use the hosted runner's cached Python 3.12 even when Ubuntu's default changes.
  python_bin=$(find "$RUNNER_TOOL_CACHE/Python" -path '*/3.12.*/x64/bin/python3.12' | sort -V | tail -1)
  "${python_bin:-python3.12}" -m venv "$RUNNER_TEMP/bench"
  source "$RUNNER_TEMP/bench/bin/activate"
  echo "$VIRTUAL_ENV/bin" >> "$GITHUB_PATH"
  python -m pip install --only-binary=:all: --no-deps -r requirements.txt
  python -m pip check
  # The second-server module also has dashboard cases.
  if [[ $BROWSER != true && ! " $CASES " =~ " PRSS-"(39|40|62|64|65|80|82|84|85|88|93|97)" " ]]; then return; fi
  # Hosted runners usually have the libraries needed by the headless shell.
  check_browser() {
    python -c 'from playwright.sync_api import sync_playwright
with sync_playwright() as playwright:
    playwright.chromium.launch().close()'
  }
  python -m playwright install chromium --only-shell
  if ! check_browser; then
    echo "Chromium launch failed. Installing system dependencies."
    python -m playwright install --with-deps chromium --only-shell
    check_browser
  fi
}

prepare_fixture() {
  if [[ " $CASES " =~ " DB-0"[47]" " ]]; then
    docker pull mysql:8.4.7 >/dev/null
  fi
  if [[ "$CLUSTER" == deployment || "$CLUSTER" == applications || "$CLUSTER" == lifecycle ||
        " $CASES " == *" DEP-01 "* ||
        " $CASES " =~ " PRSS-"(44|48|49|50|71|72|73|74|75|76|80|83|85)" " ||
        " $CASES " =~ " GO-0"[1245]" " || " $CASES " =~ " FZ-"(0[689]|10)" " ||
        " $CASES " =~ " PR"(AP|SV|RL|UP|CP|VR|PT|PV|BD|CD|DC|VB|CC|NT|CL|NF|PC|UX|GR|FM|TP|AC|SW|SC|VP|MC|OA|CG|MT|MV|CE|SQ|VS|RP|PA|GS|IR|MM|OP|PO|CH|EV|ST|PR|SY|CO|IM|LO|SR|GW|DN|KR|AE|DS|SU|IS|EM|PD|PN|SE|SD|SX|FB|PK|QU|SB|SM|BS|CQ|FP|RT)- ]]; then
    docker run -d --name fixture-registry -p 127.0.0.1:5000:5000 registry:2.8.3
    docker build -t localhost:5000/testbench:1 fixtures
    docker push localhost:5000/testbench:1
    if [[ " $CASES " == *" APP-05 "* ]]; then
      docker build --build-arg FIXTURE_PREFIX=v2- -t localhost:5000/testbench:2 fixtures
      docker push localhost:5000/testbench:2
    fi
    if [[ " $CASES " == *" APP-11 "* ]]; then
      docker build --build-arg FIXTURE_PREFIX=zero- -t localhost:5000/testbench:0 fixtures
      docker push localhost:5000/testbench:0
    fi
  fi
}

timed() {
  local label=$1 started=$SECONDS
  shift
  "$@"
  echo "$label ready in $((SECONDS - started))s"
}

timed Coolify bash ci/start.sh &
instance=$!
timed Tools install_tools &
tools=$!
timed Fixture prepare_fixture &
fixture=$!

failed=0
for pid in "$instance" "$tools" "$fixture"; do
  wait "$pid" || failed=1
done
exit "$failed"
