#!/usr/bin/env bash
# One-time: let move.sh mount the external drive without a password.
#
#   archive/laptop/setup-sudoers.sh      # asks for your sudo password once
#
# WSL mounts drives that are plugged in when it starts. For a drive plugged in
# later, move.sh runs `sudo -n mount -t drvfs E: /mnt/e`; this installs a
# sudoers rule for exactly that command (and creates /mnt/e). Rerun it if you
# change EXTERNAL_DRIVE_LETTER.
set -euo pipefail
# shellcheck source=config.sh
. "$(dirname "$(readlink -f "$0")")/config.sh"

[[ "$EXTERNAL_DRIVE_LETTER" =~ ^[A-Za-z]$ ]] || {
  echo "Set EXTERNAL_DRIVE_LETTER in archive/laptop/config.local.sh first." >&2; exit 1; }
upper=${EXTERNAL_DRIVE_LETTER^^}
lower=${EXTERNAL_DRIVE_LETTER,,}
mount_bin=$(command -v mount)

rule_file=$(mktemp)
trap 'rm -f "$rule_file"' EXIT
# ':' must be escaped in sudoers command arguments.
printf '%s ALL=(root) NOPASSWD: %s -t drvfs %s\\: /mnt/%s\n' \
  "$(id -un)" "$mount_bin" "$upper" "$lower" >"$rule_file"
cat "$rule_file"
sudo visudo -cf "$rule_file"
sudo install -m 0440 -o root -g root "$rule_file" /etc/sudoers.d/ltc-archive
sudo mkdir -p "/mnt/$lower"
echo "Installed /etc/sudoers.d/ltc-archive"
