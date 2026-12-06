#!/usr/bin/env bash
# Daily pull: copy every completed .pb file from the VM's data/raw and
# data/reconstructed to LOCAL_ROOT/store, verify each by sha256, then delete
# from the VM exactly the files that are verified here and (for data/raw)
# already stored in MongoDB by the poller.
#
# Started by Windows Task Scheduler (register-tasks.ps1); safe to run by hand
# at any time and after missed runs. Settings: config.sh / config.local.sh.
#
# Exit status: 0 = done (or another pull/move holds the lock), 1 = error
# (some files not verified, VM unreachable, ...), 3 = skipped, low storage.
set -euo pipefail
SCRIPT_NAME=pull
# shellcheck source=lib.sh
. "$(dirname "$(readlink -f "$0")")/lib.sh"

[[ -n "$LOCAL_ROOT" ]] || die "LOCAL_ROOT is not set (see archive/laptop/config.local.sh.example)"
STORE="$LOCAL_ROOT/store"
STAGING="$LOCAL_ROOT/staging"

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  log "another pull or move is running; exiting"
  exit 0
fi

work=$(mktemp -d)
trap 'rc=$?; rm -rf "$work"; ((rc)) && log "exited with status $rc"' EXIT
log "pull from $VM_USER@$VM_HOST started"

# 1. This run's file list: completed files only (the gate skips *.tmp).
ssh_vm list </dev/null >"$work/remote" || die "could not list files on the VM"
if grep -Evxq "[0-9]+ $REL_RE" "$work/remote"; then
  die "unexpected line in the VM's file list: $(grep -Evx "[0-9]+ $REL_RE" "$work/remote" | head -n 1)"
fi
sort -k2 -o "$work/remote" "$work/remote"
total=$(wc -l <"$work/remote")
if ((total == 0)); then
  log "no files on the VM"
  record_success
  exit 0
fi
cut -d' ' -f2 "$work/remote" >"$work/all"

# 2. Expected pull size: files not already in the local store.
mkdir -p "$STORE" "$STAGING"
: >"$work/to_download"
need=0
while read -r size rel; do
  if [[ ! -f "$STORE/$rel" ]]; then
    echo "$rel" >>"$work/to_download"
    need=$((need + size))
  fi
done <"$work/remote"
to_download=$(wc -l <"$work/to_download")
log "VM has $total files; $to_download to download ($(human "$need"))"

# 3. Disk space, before downloading anything.
required=$((need + PULL_MARGIN_BYTES))
check_space() {  # <path> <label>
  local free
  free=$(free_bytes "$1")
  if ((free < required)); then
    low_storage_alert "$2" "$required" "$free"
    exit 3
  fi
}
check_space "$LOCAL_ROOT" "$LOCAL_ROOT"
if [[ "$(readlink -f "$LOCAL_ROOT")" != /mnt/[a-z]/* ]]; then
  # Inside WSL: the WSL virtual disk lives on a Windows drive too.
  check_space "$WSL_HOST_DRIVE" "$WSL_HOST_DRIVE (holds the WSL disk)"
fi

# 4. Checksums on the VM for every listed file.
ssh_vm sha256 <"$work/all" >"$work/remote_sha" || die "could not checksum files on the VM"
declare -A remote_sha=()
while read -r hash rel; do
  [[ "$hash" =~ ^[0-9a-f]{64}$ && "$rel" =~ ^$REL_RE$ ]] || die "unexpected checksum line: $hash $rel"
  remote_sha[$rel]=$hash
done <"$work/remote_sha"

# 5. Download into staging.
download_failed=0
if ((to_download > 0)); then
  if ! ssh_vm tar <"$work/to_download" |
       tar -x -f - -C "$STAGING" --no-same-owner --no-same-permissions; then
    log "ERROR: the download was interrupted; verifying what arrived"
    download_failed=1
  fi
fi

# 6. Verify, and move verified downloads into the store.
: >"$work/verified"
copied=0 already=0 failed=0
manifest="$LOG_DIR/runs/pull-$(date +%Y%m%dT%H%M%S).tsv"
mkdir -p "$LOG_DIR/runs"
printf 'file\tresult\tdeleted_on_vm\n' >"$manifest.tmp"
while read -r rel; do
  expected=${remote_sha[$rel]:-}
  if [[ -z "$expected" ]]; then
    result="gone from VM before checksum"
  elif [[ -f "$STORE/$rel" ]]; then
    if [[ "$(sha256_of "$STORE/$rel")" == "$expected" ]]; then
      result="already local"; already=$((already + 1))
    else
      result="LOCAL COPY DIFFERS"; failed=$((failed + 1))
      log "ERROR: $STORE/$rel differs from the VM's copy; left both alone"
    fi
  elif [[ -f "$STAGING/$rel" ]]; then
    if [[ "$(sha256_of "$STAGING/$rel")" == "$expected" ]]; then
      mkdir -p "$(dirname "$STORE/$rel")"
      mv -n -- "$STAGING/$rel" "$STORE/$rel"
      result="copied"; copied=$((copied + 1))
    else
      rm -f -- "$STAGING/$rel"
      result="CHECKSUM MISMATCH"; failed=$((failed + 1))
      log "ERROR: $rel failed verification; will retry next run"
    fi
  else
    result="NOT DOWNLOADED"; failed=$((failed + 1))
  fi
  case "$result" in copied|"already local") echo "$rel" >>"$work/verified" ;; esac
  printf '%s\t%s\n' "$rel" "$result" >>"$work/results"
done <"$work/all"
find "$STAGING" -mindepth 1 -type d -empty -delete 2>/dev/null || true
log "verified $(wc -l <"$work/verified") of $total ($copied copied, $already already local, $failed failed)"

# 7. What may be deleted on the VM: verified, and for data/raw, polled at or
#    before the newest stored feedTimestamp minus the margin.
declare -A cutoff=()
if ssh_vm watermark </dev/null >"$work/watermark"; then
  while read -r feed seconds; do
    if [[ "$feed" =~ ^(trip_updates|vehicle_positions)$ && "$seconds" =~ ^[0-9]+$ ]]; then
      cutoff[$feed]=$(date -u -d "@$((seconds - WATERMARK_MARGIN_S))" +%Y%m%dT%H%M%SZ)
      log "watermark $feed: stored up to $(date -u -d "@$seconds" +%FT%TZ)"
    fi
  done <"$work/watermark"
else
  log "ERROR: could not read the watermark from MongoDB; no data/raw files will be deleted"
  download_failed=1
fi

: >"$work/delete"
unprocessed=0
while read -r rel; do
  name=${rel##*/}
  stamp=${name%%_*}
  feed=${name#*_}; feed=${feed%.pb}
  if [[ "$rel" == reconstructed/* ]]; then
    echo "$rel" >>"$work/delete"
  elif [[ -n "${cutoff[$feed]:-}" && ! "$stamp" > "${cutoff[$feed]}" ]]; then
    echo "$rel" >>"$work/delete"
  else
    unprocessed=$((unprocessed + 1))
  fi
done <"$work/verified"

# 8. Delete on the VM, by exact name.
deleted=0
: >"$work/deleted"
if [[ -s "$work/delete" ]]; then
  if ssh_vm rm <"$work/delete" >"$work/rm_out"; then
    sed -n 's/^deleted //p' "$work/rm_out" >"$work/deleted"
    deleted=$(wc -l <"$work/deleted")
  else
    log "ERROR: deleting files on the VM failed"
    download_failed=1
  fi
fi

declare -A was_deleted=()
while read -r rel; do was_deleted[$rel]=1; done <"$work/deleted"
while IFS=$'\t' read -r rel result; do
  printf '%s\t%s\t%s\n' "$rel" "$result" "$([[ -n "${was_deleted[$rel]:-}" ]] && echo yes || echo no)"
done <"$work/results" >>"$manifest.tmp"
mv "$manifest.tmp" "$manifest"

left=$((total - deleted))
log "deleted $deleted on the VM; left $left there ($unprocessed verified but not yet in MongoDB, $failed not verified); details in $manifest"

if ((failed > 0 || download_failed)); then
  exit 1
fi
record_success
log "pull finished"
