#!/usr/bin/env bash
# One-off switch to raw .pb archiving, on the VM, from the project folder:
#
#   archive/vm/convert-legacy.sh --dry-run   # only counts; changes nothing
#   archive/vm/convert-legacy.sh
#
# 1. builds the images and starts the fetcher (raw files from now on);
# 2. stops the poller and renames trip_updates / vehicle_observations to
#    *_legacy, recreating them empty (collector/convert_legacy.py rename);
# 3. starts everything (the new poller stores the fetcher's files);
# 4. rebuilds .pb files from the legacy documents into data/reconstructed and
#    copies the other fields into the live collections (convert_legacy.py
#    convert). Historical pages show partial history until this finishes.
#
# Safe to rerun. Back up Mongo first (mongodump). The *_legacy collections are
# left in place: drop them once you're satisfied.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")/../.."

if [[ "${1:-}" == "--dry-run" ]]; then
  docker compose build poller convert
  docker compose run --rm convert rename --dry-run
  docker compose run --rm convert convert --dry-run
  exit 0
fi

mkdir -p data/raw data/state data/reconstructed
docker compose build
docker compose up -d fetcher
docker compose stop poller
docker compose run --rm convert rename
docker compose up -d
docker compose run --rm convert convert
echo "Done. Check the counts above, then drop trip_updates_legacy and"
echo "vehicle_observations_legacy when you no longer need them."
