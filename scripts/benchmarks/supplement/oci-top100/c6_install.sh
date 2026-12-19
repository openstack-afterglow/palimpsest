#!/bin/bash
# Runs as root on the isolated C6 VM. Inputs: SERIAL (data volume serial), KERNEL_SHA, CONFIG_SHA.
# Staged files and their hashes are verified before anything is installed.
set -euo pipefail
STAGE=/home/c6op/stage
cd "$STAGE"
sha256sum -c SHA256SUMS

export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends qemu-system-x86 qemu-utils libvirt-daemon-system libvirt-clients \
  python3-libvirt python3-venv python3-pip squashfs-tools skopeo acl e2fsprogs ca-certificates dnsmasq-base \
  iptables ovmf
systemctl enable --now libvirtd.service || systemctl enable --now virtqemud.service
test "$(python3 -c "import fcntl,os;print(fcntl.ioctl(os.open('/dev/kvm',os.O_RDWR),0xAE00))")" = 12

# Data volume: refuse to format anything that already carries a signature.
dev="/dev/disk/by-id/virtio-${SERIAL:0:20}"
test -b "$dev"
if blkid "$dev" >/dev/null 2>&1; then echo "data volume already has a filesystem" >&2; exit 2; fi
mkfs.ext4 -q -L c6data "$dev"
install -d -m 0755 /srv/c6
mount "$dev" /srv/c6
install -d -m 0755 /srv/c6/boot /srv/c6/work /srv/c6/run /srv/c6/src

install -o root -g root -m 0400 "$STAGE/vmlinuz" /srv/c6/boot/vmlinuz
install -o root -g root -m 0400 "$STAGE/kernel.config" /srv/c6/boot/kernel.config
test "$(sha256sum /srv/c6/boot/vmlinuz | cut -d' ' -f1)" = "$KERNEL_SHA"
test "$(sha256sum /srv/c6/boot/kernel.config | cut -d' ' -f1)" = "$CONFIG_SHA"

tar -xf "$STAGE/palimpsest-src.tar" -C /srv/c6/src
python3 -m venv --system-site-packages /srv/c6/venv
/srv/c6/venv/bin/pip install -q --no-deps /srv/c6/src
/srv/c6/venv/bin/python -c "import libvirt, palimpsest_local"
install -m 0644 "$STAGE"/c6_run.py "$STAGE"/c6_static.py "$STAGE"/c6_probes.json "$STAGE"/pinned.json /srv/c6/run/

cat > /srv/c6/env.sh <<ENV
export PALIMPSEST_OCI_KERNEL=/srv/c6/boot/vmlinuz
export PALIMPSEST_OCI_KERNEL_DIGEST=sha256:$KERNEL_SHA
export PALIMPSEST_OCI_KERNEL_CONFIG=/srv/c6/boot/kernel.config
export PALIMPSEST_OCI_KERNEL_CONFIG_DIGEST=sha256:$CONFIG_SHA
export PALIMPSEST_OCI_PACKER=/usr/bin/mksquashfs
export PALIMPSEST_STATE_HOME=/srv/c6/rt/state
export PATH=/srv/c6/venv/bin:\$PATH
ENV
source /srv/c6/env.sh
palimpsest oci init-runtime /srv/c6/rt

{
  echo "== versions"
  . /etc/os-release; echo "$PRETTY_NAME"; uname -r
  qemu-system-x86_64 --version | sed -n 1p
  libvirtd --version
  mksquashfs -version | sed -n 1p
  skopeo --version
  /srv/c6/venv/bin/pip list --format=freeze 2>/dev/null | grep -i -E 'palimpsest|hatchling|libvirt' || true
  virsh -c qemu:///system version | sed -n 1,3p
} | tee /srv/c6/run/versions.txt
echo INSTALL_OK
