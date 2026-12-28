#!/usr/bin/env bash
# In a fresh Ubuntu Docker container with --init, provide one virtual kernel,
# QEMU, e2fsprogs, Samba, smbclient, python3-impacket and iproute2.
# Disconnect the container from all networks, then copy the reviewed source
# and test files into /qualification. Run bash tests/share_linux_qemu_probe.sh
# from that directory and destroy the container when the trial is complete.
set -euo pipefail
umask 077

if [[ $(id -u) != 0 || ! -f /.dockerenv || $(cat /proc/1/comm) != docker-init || $(ls /sys/class/net) != lo ]]; then
    echo 'Use a fresh disposable Docker container with --init and only loopback networking.' >&2
    exit 1
fi

repo=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
if [[ $repo != /qualification || ! -f $repo/src/craft_archive/linux_share.py ]]; then
    echo 'Copy the reviewed adapter and test sources into /qualification.' >&2
    exit 1
fi

mapfile -t kernels < <(find /boot -maxdepth 1 -name 'vmlinuz-*' -type f)
[[ ${#kernels[@]} == 1 ]]
kernel=${kernels[0]}
version=${kernel#/boot/vmlinuz-}
for setting in CONFIG_UNICODE CONFIG_EXT4_FS CONFIG_VIRTIO_BLK CONFIG_VIRTIO_PCI; do
    grep -qx "$setting=y" "/boot/config-$version"
done

scratch=$(mktemp -d /tmp/archive-linux-qemu.XXXXXXXX)
cleanup() {
    rm -rf --one-file-system -- "$scratch"
    [[ ! -e $scratch ]]
}
trap cleanup EXIT

guest=$scratch/guest
mkdir "$guest"
tar -C / --one-file-system --exclude='./qualification' --exclude='./proc' --exclude='./sys' \
    --exclude='./dev' --exclude='./run' --exclude='./tmp' --exclude='./root' --exclude='./home' \
    --exclude='./var/lib/apt/lists' --exclude='./var/cache/apt' --exclude='./etc/resolv.conf' \
    --exclude='./etc/hostname' --exclude='./etc/hosts' --exclude='./sbin/docker-init' --exclude='./.dockerenv' -cf - . |
tar -C "$guest" -xf -
install -d -m 0755 "$guest/dev" "$guest/proc" "$guest/sys" "$guest/run" "$guest/probe/tests"
install -d -m 1777 "$guest/tmp"
cp -a "$repo/src" "$guest/probe/src"
for fixture in share_linux_qemu_probe.py share_samba_probe.py share_smb_name_probe.py test_share_backing.py test_share_transfer.py; do
    install -m 0644 "$repo/tests/$fixture" "$guest/probe/tests/$fixture"
done

cat > "$guest/archive-init" <<'GUEST'
#!/bin/bash
set -u
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
[[ $$ == 1 ]] || exit 99
mountpoint -q /proc || mount -t proc proc /proc
grep -qw 'archive_share_qemu=1' /proc/cmdline || exit 99
mountpoint -q /sys || mount -t sysfs sys /sys
rc=1
if ip link set lo up && mkdir -p /casefold /tmp/share-journals && mount -t ext4 -o nodev,nosuid /dev/vdb /casefold; then
    if mkdir /casefold/trial && chattr +F /casefold/trial && lsattr -d /casefold/trial | grep -Eq '^[A-Za-z-]*F[A-Za-z-]* '; then
        printf 'Guest kernel with real ext4 casefold: '
        uname -r
        PYTHONPATH=/probe/src python3 -B /probe/tests/share_linux_qemu_probe.py
        rc=$?
    fi
    if rmdir /casefold/trial /tmp/share-journals && umount /casefold && ! mountpoint -q /casefold; then
        echo 'Guest mount and fixture roots removed'
    else
        rc=1
    fi
fi
echo "ARCHIVE_SHARE_QEMU_GUEST_EXIT=$rc"
sync
python3 -B -c 'import ctypes; ctypes.CDLL(None).reboot(0x4321fedc)'
while true; do sleep 60; done
GUEST
chmod 0700 "$guest/archive-init"

truncate -s 1400M "$scratch/root.ext4"
mkfs.ext4 -q -F -d "$guest" "$scratch/root.ext4"
truncate -s 96M "$scratch/case.ext4"
mkfs.ext4 -q -F -O casefold -E encoding=utf8 "$scratch/case.ext4"

echo "Starting one offline QEMU guest with $version"
console="$scratch/guest-console.log"
if ! timeout --signal=TERM --kill-after=10 200 qemu-system-x86_64 \
    -machine pc,accel=tcg -cpu max -smp 1 -m 768 -nodefaults -no-user-config \
    -display none -monitor none -serial stdio -nic none -no-reboot \
    -kernel "$kernel" \
    -append 'root=/dev/vda rw rootwait console=ttyS0,115200 init=/archive-init quiet loglevel=3 panic=5 archive_share_qemu=1' \
    -drive "file=$scratch/root.ext4,format=raw,if=virtio" \
    -drive "file=$scratch/case.ext4,format=raw,if=virtio" \
    </dev/null >"$console" 2>&1 || [[ $(grep -c '^ARCHIVE_SHARE_QEMU_GUEST_EXIT=0' "$console") != 1 ]]; then
    tail -n 35 "$console"
    exit 1
fi

grep -E 'Guest kernel with real ext4 casefold|Guest inventory:|Adapter evidence:|Object evidence:|Guest mount|ARCHIVE_SHARE_QEMU_GUEST_EXIT' "$console"
