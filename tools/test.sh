#!/usr/bin/env bash
# Testy v obrazu Home Assistantu: tools/test.sh [tests.test_mqtt_map]
set -euo pipefail
cd "$(dirname "$0")/.."
MSYS_NO_PATHCONV=1 docker run --rm --entrypoint python3 -v "$(pwd -W):/src" -w /src \
  ghcr.io/home-assistant/home-assistant:stable -m unittest ${1:-discover -s tests -t .} -v
