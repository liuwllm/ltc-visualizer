# Shared helpers for pull.sh and move.sh. Source after setting SCRIPT_NAME.

# shellcheck source=config.sh
. "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/config.sh"

# A completed raw or reconstructed file, relative to the data/store root.
REL_RE='(raw|reconstructed)/[0-9]{4}/[0-9]{2}/[0-9]{2}/[0-9]{8}T[0-9]{6}Z_(trip_updates|vehicle_positions)\.pb'

mkdir -p "$STATE_DIR" "$LOG_DIR"
LOG_FILE="$LOG_DIR/$SCRIPT_NAME.log"

log() { printf '%s [%s] %s\n' "$(date '+%F %T%z')" "$SCRIPT_NAME" "$*" >>"$LOG_FILE"; }
die() { log "ERROR: $*"; exit 1; }

# Everything the script prints (and any unexpected failure) goes to the log too.
exec > >(tee -a "$LOG_FILE") 2>&1
trap 'rc=$?; ((rc)) && log "exited with status $rc"' EXIT

ssh_vm() {
  ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes \
      -o StrictHostKeyChecking=yes -o ConnectTimeout=20 \
      -o ServerAliveInterval=30 -o ServerAliveCountMax=4 \
      "$VM_USER@$VM_HOST" "$@"
}

sha256_of() { sha256sum -- "$1" | cut -c1-64; }

# Free bytes on the filesystem holding $1 (or its nearest existing parent).
free_bytes() {
  local path=$1
  while [[ ! -e "$path" ]]; do path=$(dirname "$path"); done
  df -B1 --output=avail -- "$path" | tail -n 1 | tr -d ' '
}

human() { numfmt --to=iec --suffix=B --format='%.1f' "$1"; }

# Show a Windows message box without waiting for it to be closed (the tasks
# only run while I'm logged in, so it appears on my desktop).
message_box() {
  local title=$1 text=$2
  text=${text//\'/}
  title=${title//\'/}
  (cd /mnt/c 2>/dev/null || cd /
   cmd.exe /c start "" powershell.exe -NoProfile -WindowStyle Hidden -Command \
     "Add-Type -AssemblyName PresentationFramework; [System.Windows.MessageBox]::Show('$text', '$title') | Out-Null"
  ) >/dev/null 2>&1 || log "could not show the Windows message box"
}

# Log, write an alert file and show a message box.
low_storage_alert() {
  local where=$1 need=$2 free=$3
  local text="LTC archive ($SCRIPT_NAME): not enough space on $where. Needed $(human "$need"), free $(human "$free"). Nothing was copied."
  log "LOW STORAGE: $text"
  mkdir -p "$LOG_DIR/alerts"
  printf '%s %s\n' "$(date '+%F %T%z')" "$text" >"$LOG_DIR/alerts/low-storage.txt"
  message_box "LTC archive: low storage" "$text"
}

record_success() { date '+%F %T%z' >"$STATE_DIR/$SCRIPT_NAME.last-success"; }
