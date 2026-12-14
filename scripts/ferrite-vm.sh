#!/bin/bash
# Diskless Ferrite guest with a BusyBox serial shell. No host PCI, disks or networking.
# FERRITE=/path/to/kernel overrides the release build. Requires static busybox.
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.cargo/bin:$HOME/.local/bin:$PATH"
mode=${1:---shell}
case "$mode" in
    --shell|--test) ;;
    *) echo "Usage: $0 [--shell|--test]" >&2; exit 2 ;;
esac
if [[ -z ${FERRITE:-} ]]; then
    cargo build --release --manifest-path kernel/Cargo.toml
    FERRITE=target/x86_64-unknown-none/release/ferrite
fi
mkdir -p build
vm=$(mktemp -d build/ferrite-vm.XXXXXXXX)
trap 'rm -rf -- "$vm"' EXIT
mkdir -p "$vm/root"/{bin,dev,proc,sys,tmp}
cc -O2 -static -Wall -Wextra -I/usr/include/libdrm tests/drm/syncobj-eventfd.c -o "$vm/root/bin/syncobj-eventfd"
cp "$(command -v busybox)" "$vm/root/bin/busybox"
ln -s busybox "$vm/root/bin/sh"
cat > "$vm/root/init" <<'INIT'
#!/bin/sh
export PATH=/bin
export ENV=/vm-profile
/bin/busybox --install -s /bin
/bin/busybox mount -t proc proc /proc
/bin/busybox mount -t sysfs sysfs /sys
uname -sr
syncobj-eventfd || exit 1
if /bin/busybox grep -qw vmtest /proc/cmdline; then exit 0; fi
echo "Ferrite guest shell. Type exit to return to the host."
export PS1="ferrite-vm # "
exec /bin/sh -i +m </dev/ttyS0 >/dev/ttyS0 2>&1
INIT
echo "alias ls='ls --color=never'" > "$vm/root/vm-profile"
chmod 755 "$vm/root/init"
(cd "$vm/root"; find . | cpio -o -H newc --quiet) > "$vm/root.cpio"
args=(-machine q35 -accel tcg -cpu max -smp "${SMP:-2}" -m "${MEM:-1G}" -vga std
      -display none -monitor none -serial stdio -no-reboot -nic none
      -device isa-debug-exit,iobase=0xf4,iosize=4 -kernel "$FERRITE" -initrd "$vm/root.cpio")
rc=0
if [[ $mode = --test ]]; then
    timeout -k 2 "${TIMEOUT:-45}" qemu-system-x86_64 "${args[@]}" -append 'console=ttyS0 vmtest' \
        </dev/null > "$vm/serial.log" 2>&1 || rc=$?
    cat "$vm/serial.log"
    grep -q '^PASS syncobj-eventfd' "$vm/serial.log"
    grep -q 'init exited with status 0x0' "$vm/serial.log"
else
    qemu-system-x86_64 "${args[@]}" -append 'console=ttyS0' || rc=$?
fi
# Ferrite's isa-debug-exit success code is encoded as (0 << 1) | 1.
[[ $rc = 0 || $rc = 1 ]] || exit "$rc"
