# Settings for the laptop archive scripts (pull.sh, move.sh, setup-*.sh).
#
# Don't edit this file: put your settings in config.local.sh next to it
# (gitignored; copy config.local.sh.example). Each setting can also come from
# the environment; config.local.sh wins over the environment.

_config_dir=$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")
# shellcheck source=/dev/null
[[ -f "$_config_dir/config.local.sh" ]] && . "$_config_dir/config.local.sh"

# --- VM -------------------------------------------------------------------
: "${VM_HOST:=159.89.116.149}"
: "${VM_USER:=root}"
# Dedicated key, no passphrase, restricted on the VM to ltc-archive-gate.
: "${SSH_KEY:=$HOME/.ssh/ltc_archive}"
# Your own key for the VM, only used by setup-ssh.sh --install.
: "${ADMIN_SSH_KEY:=$HOME/.ssh/vps}"
# The project's data folder on the VM (for setup-ssh.sh --install).
: "${VM_DATA_DIR:=/root/ltc-visualizer/data}"

# --- Local store ----------------------------------------------------------
# Required. Holds store/ (verified files) and staging/ (downloads in
# progress). Prefer a Windows drive path such as /mnt/d/ltc-archive: files
# deleted inside the WSL filesystem don't give space back to Windows unless
# the WSL disk is in sparse mode.
: "${LOCAL_ROOT:=}"
# Windows drive holding the WSL virtual disk, checked too when LOCAL_ROOT is
# inside WSL.
: "${WSL_HOST_DRIVE:=/mnt/c}"
# Free space to keep on top of a pull, in bytes.
: "${PULL_MARGIN_BYTES:=1000000000}"
# Only delete raw files on the VM polled at or before (newest stored
# feedTimestamp - this). Same as the poller's WATERMARK_MARGIN_S.
: "${WATERMARK_MARGIN_S:=120}"

# --- External drive -------------------------------------------------------
# Required for move.sh: drive letter (e.g. E) and folder on that drive.
: "${EXTERNAL_DRIVE_LETTER:=}"
: "${EXTERNAL_DEST_DIR:=ltc-archive}"
: "${MOVE_MARGIN_BYTES:=1000000000}"
# How long move.sh waits for a running pull before giving up, in seconds.
: "${MOVE_LOCK_WAIT:=3600}"

# --- Logs, state, lock ----------------------------------------------------
: "${STATE_DIR:=$HOME/.local/state/ltc-archive}"
: "${LOG_DIR:=$STATE_DIR/logs}"
# Shared by pull.sh and move.sh so they never run at the same time.
: "${LOCK_FILE:=$STATE_DIR/archive.lock}"

# Task times are set when registering the tasks (register-tasks.ps1).
