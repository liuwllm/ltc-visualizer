#!/usr/bin/env bash
# One-time SSH setup for the archive scripts.
#
#   archive/laptop/setup-ssh.sh            # create the key, print what to add on the VM
#   archive/laptop/setup-ssh.sh --install  # also install it on the VM (asks for
#                                          # your ~/.ssh/vps passphrase once)
#
# Creates SSH_KEY (ed25519, no passphrase, so Task Scheduler can use it
# unattended). On the VM the key is restricted to ltc-archive-gate, which only
# lists, checksums, sends and deletes raw .pb files and reads the Mongo
# watermark. --install copies the gate to /usr/local/bin, writes
# /etc/ltc-archive-gate.conf (DATA_DIR=$VM_DATA_DIR) and adds the key to root's
# authorized_keys (idempotent), using ADMIN_SSH_KEY. Safe to rerun.
set -euo pipefail
here=$(dirname "$(readlink -f "$0")")
# shellcheck source=config.sh
. "$here/config.sh"

if [[ ! -f "$SSH_KEY" ]]; then
  ssh-keygen -q -t ed25519 -N '' -C "ltc-archive@$(hostname)" -f "$SSH_KEY"
  echo "Created $SSH_KEY"
fi
chmod 600 "$SSH_KEY"
line="restrict,command=\"/usr/local/bin/ltc-archive-gate\" $(cat "$SSH_KEY.pub")"

if [[ "${1:-}" != "--install" ]]; then
  cat <<EOF
Add this line to /root/.ssh/authorized_keys on $VM_HOST:

$line

and install the gate there:

  scp -i $ADMIN_SSH_KEY $here/../vm/ltc-archive-gate $VM_USER@$VM_HOST:/usr/local/bin/ltc-archive-gate
  ssh -i $ADMIN_SSH_KEY $VM_USER@$VM_HOST 'chmod 755 /usr/local/bin/ltc-archive-gate && echo DATA_DIR=$VM_DATA_DIR > /etc/ltc-archive-gate.conf'

Or run this script again with --install to do both.
EOF
  exit 0
fi

admin=(-i "$ADMIN_SSH_KEY" -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes)
# One connection (one passphrase prompt): the gate arrives on stdin.
ssh "${admin[@]}" "$VM_USER@$VM_HOST" "
  set -e
  cat > /usr/local/bin/ltc-archive-gate.new
  chmod 755 /usr/local/bin/ltc-archive-gate.new
  mv /usr/local/bin/ltc-archive-gate.new /usr/local/bin/ltc-archive-gate
  [ -f /etc/ltc-archive-gate.conf ] || echo 'DATA_DIR=$VM_DATA_DIR' > /etc/ltc-archive-gate.conf
  [ -d '$VM_DATA_DIR' ] || echo 'warning: $VM_DATA_DIR does not exist yet on the VM'
  mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys
  grep -qxF '$line' ~/.ssh/authorized_keys || echo '$line' >> ~/.ssh/authorized_keys
  chmod 600 ~/.ssh/authorized_keys
" <"$here/../vm/ltc-archive-gate"
echo "Installed the gate and the key on $VM_HOST."

echo "Testing the archive key..."
if ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes \
     "$VM_USER@$VM_HOST" list </dev/null | head -n 3; then
  echo "OK: the archive key works and is limited to the gate."
else
  echo "The test failed; check /var/log/ltc-archive-gate.log on the VM." >&2
  exit 1
fi
