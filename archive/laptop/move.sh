#!/usr/bin/env bash
# Daily move: copy every verified file in LOCAL_ROOT/store to the external
# drive (EXTERNAL_DRIVE_LETTER:\EXTERNAL_DEST_DIR), keeping date subfolders,
# verify each copy by sha256, and only then delete the local original.
#
# Started by Windows Task Scheduler (register-tasks.ps1); safe to run by hand
# at any time. If the drive isn't plugged in, it logs that and exits 0.
# Settings: config.sh / config.local.sh.
#
# Exit status: 0 = done or nothing to do, 1 = error (some files not
# verified, drive couldn't be mounted, ...), 3 = skipped, drive too full.
set -euo pipefail
SCRIPT_NAME=move
# shellcheck source=lib.sh
. "$(dirname "$(readlink -f "$0")")/lib.sh"

[[ -n "$LOCAL_ROOT" ]] || die "LOCAL_ROOT is not set (see archive/laptop/config.local.sh.example)"
[[ "$EXTERNAL_DRIVE_LETTER" =~ ^[A-Za-z]$ ]] || die "EXTERNAL_DRIVE_LETTER must be a single letter"
STORE="$LOCAL_ROOT/store"
upper=${EXTERNAL_DRIVE_LETTER^^}
lower=${EXTERNAL_DRIVE_LETTER,,}
mount_point="/mnt/$lower"

# Wait for a running pull (or move) rather than skipping a whole day.
exec 9>"$LOCK_FILE"
if ! flock -w "$MOVE_LOCK_WAIT" 9; then
  log "the lock is still held after ${MOVE_LOCK_WAIT}s; exiting"
  exit 0
fi

drive_present() {
  (cd /mnt/c 2>/dev/null || cd /; cmd.exe /c "if exist ${upper}:\\ (echo yes)") 2>/dev/null |
    tr -d '\r' | grep -qx yes
}
if ! drive_present; then
  log "drive ${upper}: is not plugged in; nothing to do"
  exit 0
fi
if ! mountpoint -q "$mount_point"; then
  # WSL mounts drives present when it starts; this covers one plugged in later.
  sudo -n mount -t drvfs "${upper}:" "$mount_point" ||
    die "could not mount ${upper}: at $mount_point (run archive/laptop/setup-sudoers.sh once)"
  log "mounted ${upper}: at $mount_point"
fi
ls "$mount_point" >/dev/null 2>&1 || die "$mount_point is mounted but unreadable (drive unplugged?)"
DEST="$mount_point/$EXTERNAL_DEST_DIR"

work=$(mktemp -d)
trap 'rc=$?; rm -rf "$work"; ((rc)) && log "exited with status $rc"' EXIT

# Only completed, verified files: what pull.sh moved into the store (staging,
# *.part and *.tmp never match).
if [[ -d "$STORE" ]]; then
  (cd "$STORE" && find raw reconstructed -type f -name '*.pb' -printf '%s %p\n' 2>/dev/null || true) |
    grep -Ex "[0-9]+ $REL_RE" | sort -k2 >"$work/files" || true
else
  : >"$work/files"
fi
total=$(wc -l <"$work/files")
if ((total == 0)); then
  log "no files in $STORE to move"
  record_success
  exit 0
fi
bytes=$(awk '{s += $1} END {print s + 0}' "$work/files")
log "moving $total files ($(human "$bytes")) to $DEST"

mkdir -p "$DEST"
required=$((bytes + MOVE_MARGIN_BYTES))
free=$(free_bytes "$DEST")
if ((free < required)); then
  low_storage_alert "drive ${upper}:" "$required" "$free"
  exit 3
fi

moved=0 already=0 failed=0
while read -r _ rel; do
  src="$STORE/$rel"
  dst="$DEST/$rel"
  hash=$(sha256_of "$src")
  if [[ -f "$dst" ]]; then
    if [[ "$(sha256_of "$dst")" == "$hash" ]]; then
      rm -f -- "$src"
      already=$((already + 1))
    else
      log "ERROR: $dst already exists with different contents; kept $src"
      failed=$((failed + 1))
    fi
    continue
  fi
  mkdir -p "$(dirname "$dst")"
  if cp -- "$src" "$dst.part" && sync -- "$dst.part" &&
     [[ "$(sha256_of "$dst.part")" == "$hash" ]] && mv -n -- "$dst.part" "$dst" &&
     [[ -f "$dst" && ! -e "$dst.part" ]]; then
    rm -f -- "$src"
    moved=$((moved + 1))
  else
    rm -f -- "$dst.part"
    log "ERROR: copying $rel failed verification; kept the local copy"
    failed=$((failed + 1))
  fi
done <"$work/files"

find "$STORE" -mindepth 1 -type d -empty -delete 2>/dev/null || true
log "moved $moved, $already were already on the drive (local copy deleted), $failed failed"

((failed == 0)) || exit 1
record_success
log "move finished"
