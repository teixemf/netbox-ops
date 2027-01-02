#!/usr/bin/env bash
# Run only on an ephemeral GitHub-hosted CI runner. No host files are shared.
set -Eeuo pipefail
umask 077
stage=preflight
vm_pid=
tmp=
started=$SECONDS
fail() { printf '::error::Rocky VM host failed at %s\n' "$stage"; exit 1; }
cleanup() {
  if [[ -n "$vm_pid" ]]; then
    kill -KILL "$vm_pid" 2>/dev/null || true
    wait "$vm_pid" 2>/dev/null || true
  fi
  if [[ -n "$tmp" ]]; then rm -rf -- "$tmp"; fi
}
trap cleanup EXIT
trap fail ERR
trap 'exit 1' INT TERM
[[ "${GITHUB_ACTIONS:-}" == true && "${RUNNER_ENVIRONMENT:-}" == github-hosted ]]
[[ -z "${GH_TOKEN:-}${GITHUB_TOKEN:-}" && -c /dev/kvm ]]
[[ $(uname -m) == x86_64 ]]
repo=$GITHUB_WORKSPACE
tmp=$(mktemp -d "$RUNNER_TEMP/rocky-ci.XXXXXXXX")
cd "$tmp"
# Keep enough space for the prepared disk and one independent runtime overlay.
[[ $(df -B1 --output=avail "$tmp" | tail -1) -ge 10737418240 ]]
head=$(git -C "$repo" rev-parse HEAD)
tree=$(git -C "$repo" rev-parse 'HEAD^{tree}')
expected_head=${ROCKY_PR_HEAD:-$GITHUB_SHA}
[[ "$expected_head" =~ ^[0-9a-f]{40}$ && "$tree" =~ ^[0-9a-f]{40}$ ]]
if [[ "$head" != "$expected_head" ]]; then
  [[ $(git -C "$repo" rev-parse HEAD^2) == "$expected_head" ]]
fi
[[ $(git -C "$repo" rev-parse "$expected_head^{tree}") == "$tree" ]]
[[ -z $(git -C "$repo" status --porcelain --untracked-files=no) ]]
# Root tar preserves archived modes. Keep the checkout free of group/other writes.
git -C "$repo" -c tar.umask=0022 archive --format=tar "$tree" | gzip -n > product.tar.gz
archive_hash=$(sha256sum product.tar.gz | cut -d' ' -f1)
printf 'PASS: PR head %s, checkout %s, tree %s, source archive SHA-256 %s\n' \
  "$expected_head" "$head" "$tree" "$archive_hash"

stage=image-trust
python3 -I -B "$repo/scripts/ci/rocky_ci_trust.py" "$tmp/trust" | tee -a "$GITHUB_STEP_SUMMARY"
image="$tmp/trust/Rocky-9-GenericCloud-Base-9.9-20261112.0.x86_64.qcow2"
qemu-img info -f qcow2 --output=json "$image" | python3 -I -c '
import json, sys
info = json.load(sys.stdin)
data = info["format-specific"]["data"]
assert "backing-filename" not in info and "data-file" not in data
assert not data.get("corrupt") and info["virtual-size"] <= 12 * 1024**3
'
image_hash=$(sha256sum "$image" | cut -d' ' -f1)

qemu_boot_error() {
  # This is QEMU's private host stderr, with guest serial output disabled.
  # Emit a fixed category only, even when stderr contains paths or arguments.
  head -c 8192 -- "$1" | LC_ALL=C awk '
    found || /^qemu-system-x86_64: warning:/ { next }
    /^KVM internal error[.:]/ { print "kvm-runtime"; found=1; next }
    /^qemu-system-x86_64: / {
      line = tolower($0)
      if (line ~ /could not set up host forwarding rule|failed to bind.*address already in use/)
        category = "host-forward"
      else if (line ~ /failed to get .*lock|failed to lock byte|another process using the image/)
        category = "disk-lock"
      else if (line ~ /no space left on device|disk quota exceeded/)
        category = "storage-full"
      else if (line ~ /failed to initialize kvm|could not (access|open).*kvm|kvm acceleration not available|failed to create kvm|kvm_create_vm\)? failed|kvm version (too old|not supported)|kvm does not support/) {
        operation = "initialize"
        if (line ~ /could not (access|open).*kvm/) operation = "open-device"
        else if (line ~ /failed to create kvm|kvm_create_vm\)? failed/) operation = "create-vm"
        reason = "unrecognized"
        if (line ~ /permission denied/) reason = "permission-denied"
        else if (line ~ /operation not permitted/) reason = "operation-not-permitted"
        else if (line ~ /no such file or directory|no such device/) reason = "device-missing"
        else if (line ~ /device or resource busy|resource temporarily unavailable/) reason = "resource-busy"
        else if (line ~ /acceleration not available|not supported|function not implemented|kvm version too old|kvm does not support/) reason = "unsupported"
        else if (line ~ /cannot allocate memory|out of memory/) reason = "memory-allocation"
        else if (line ~ /invalid argument/) reason = "invalid-argument"
        else if (line ~ /input\/output error|i\/o error/) reason = "host-io"
        category = "kvm-setup operation=" operation " reason=" reason
      }
      else if (line ~ /could not allocate|cannot allocate memory|failed to allocate/)
        category = "memory-allocation"
      else if (line ~ /could not open.*permission denied|block node is read-only|failed to open.*permission denied/)
        category = "disk-permission"
      else if (line ~ /could not open|failed to open|backing file|not in qcow2 format/)
        category = "disk-open"
      else if (line ~ /input\/output error|i\/o error/)
        category = "host-io"
      else if (line ~ /terminating on signal/)
        category = "host-signal"
      if (category != "") { print category; found=1 }
    }
    END { if (!found) print NR ? "unrecognized" : "no-output" }
  '
}

require_boot_process() {
  local status=0 cause
  if ! kill -0 "$vm_pid" 2>/dev/null; then
    wait "$vm_pid" || status=$?
    vm_pid=
    printf 'FAIL: QEMU exited during boot readiness (status=%s)\n' "$status" >&2
    cause=$(qemu_boot_error "$boot_dir/qemu.log" 2>/dev/null) || cause=unavailable
    printf 'QEMU host error category: %s\n' "$cause" >&2
    if [[ "$cause" == kvm-setup* ]]; then
      local device=no readable=no writable=no
      if [[ -c /dev/kvm ]]; then device=yes; fi
      if [[ -r /dev/kvm ]]; then readable=yes; fi
      if [[ -w /dev/kvm ]]; then writable=yes; fi
      printf 'KVM device access at failure: character-device=%s readable=%s writable=%s\n' \
        "$device" "$readable" "$writable" >&2
    fi
    fail
  fi
}

wait_for_boot() {
  local attempt
  for ((attempt=0; attempt<60; attempt++)); do
    require_boot_process
    if timeout 8 "${ssh_command[@]}" true 2>/dev/null; then
      if guest 'sudo cloud-init status --wait' >/dev/null 2>&1; then
        require_boot_process
        return
      fi
      require_boot_process
      fail
    fi
    sleep 3
  done
  require_boot_process
  fail
}

require_kvm_access() {
  test -c /dev/kvm || fail
  # The device can lose its ACL between launches on the hosted runner.
  if ! test -r /dev/kvm || ! test -w /dev/kvm; then
    printf 'Restoring the Rocky runner user ACL on /dev/kvm\n'
    sudo -n setfacl -m "u:$(id -un):rw" /dev/kvm || fail
  fi
  test -c /dev/kvm && test -r /dev/kvm && test -w /dev/kvm || fail
}

boot() {
  local disk=$1 name=$2 port=$3 host_type host_key
  boot_dir="$tmp/boot-$name"
  mkdir "$boot_dir"
  ssh-keygen -q -t ed25519 -N '' -f "$boot_dir/client"
  ssh-keygen -q -t ed25519 -N '' -f "$boot_dir/host"
  read -r host_type host_key _ < "$boot_dir/host.pub"
  printf '[127.0.0.1]:%s %s %s\n' "$port" "$host_type" "$host_key" > "$boot_dir/known-hosts"
  {
    printf '%s\n' '#cloud-config' 'users:' '  - default' 'ssh_pwauth: false' \
      'disable_root: true' 'ssh_deletekeys: true' 'ssh_genkeytypes: []' 'ssh_authorized_keys:'
    printf '  - %s\n' "$(cat "$boot_dir/client.pub")"
    printf '%s\n' 'ssh_keys:' '  ed25519_private: |'
    sed 's/^/    /' "$boot_dir/host"
    printf '  ed25519_public: %s\n' "$(cat "$boot_dir/host.pub")"
  } > "$boot_dir/user-data"
  printf 'instance-id: rocky-ci-%s-%s-%s\nlocal-hostname: rocky-ci-%s\n' \
    "$GITHUB_RUN_ID" "$GITHUB_RUN_ATTEMPT" "$name" "$name" > "$boot_dir/meta-data"
  cloud-localds "$boot_dir/seed.img" "$boot_dir/user-data" "$boot_dir/meta-data"
  local -a drive_options=(-drive "file=$disk,format=qcow2,if=virtio,discard=unmap"
                          -drive "file=$boot_dir/seed.img,format=raw,if=virtio,readonly=on")
  require_kvm_access
  env -i PATH=/usr/bin:/bin LC_ALL=C qemu-system-x86_64 \
    -machine q35,accel=kvm -cpu host -smp 2 -m 4096 \
    "${drive_options[@]}" \
    -netdev "user,id=net0,hostfwd=tcp:127.0.0.1:$port-:22" \
    -device virtio-net-pci,netdev=net0 \
    -display none -serial none -monitor none \
    > "$boot_dir/qemu.log" 2>&1 &
  vm_pid=$!
  ssh_command=(ssh -F /dev/null -p "$port" -i "$boot_dir/client"
    -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none -o ForwardAgent=no
    -o ClearAllForwardings=yes -o ConnectTimeout=3 -o StrictHostKeyChecking=yes
    -o GlobalKnownHostsFile=/dev/null -o "UserKnownHostsFile=$boot_dir/known-hosts"
    -o LogLevel=ERROR rocky@127.0.0.1)
  wait_for_boot
}

guest() {
  timeout --kill-after=10s 33m "${ssh_command[@]}" "$@"
}

wait_vm_exit() {
  local attempt
  for ((attempt=0; attempt<90; attempt++)); do
    if ! kill -0 "$vm_pid" 2>/dev/null; then
      wait "$vm_pid" || fail
      vm_pid=
      rm -rf -- "$boot_dir"
      return
    fi
    sleep 1
  done
  fail
}

stop_vm() {
  guest 'sudo systemctl poweroff --no-block' >/dev/null 2>&1 || true
  wait_vm_exit
}

stage=prepare
qemu-img create -q -f qcow2 -F qcow2 -b "$image" prepare.qcow2
qemu-img resize -q prepare.qcow2 12G
boot "$tmp/prepare.qcow2" prepare 2231
guest 'umask 077; cat > rocky-vm-guest.sh' < "$repo/scripts/ci/rocky-vm-guest.sh"
guest 'umask 077; cat > rocky-release-key.asc' < "$tmp/trust/release-key.asc"
key_hash=$(sha256sum "$tmp/trust/release-key.asc" | cut -d' ' -f1)
# Sanitation removes the SSH keys. Schedule poweroff in this connection
# and give SSH time to return the scheduling status before shutdown.
guest "sudo /usr/bin/bash /home/rocky/rocky-vm-guest.sh prepare $key_hash &&
  sudo systemd-run --quiet --on-active=2s --timer-property=AccuracySec=100ms \
    /usr/bin/systemctl poweroff --no-block"
echo 'PASS: prepared guest scheduled graceful poweroff'
wait_vm_exit
echo 'PASS: prepared VM exited normally'
qemu-img convert -q -c -O qcow2 prepare.qcow2 prepared.qcow2
qemu-img check -q -f qcow2 prepared.qcow2
rm -- prepare.qcow2
chmod 400 prepared.qcow2
prepared_hash=$(sha256sum prepared.qcow2 | cut -d' ' -f1)
[[ "$(sha256sum "$image" | cut -d' ' -f1)" == "$image_hash" ]]

port=2232
for scenario in external hybrid; do
  stage=$scenario
  qemu-img create -q -f qcow2 -F qcow2 -b "$tmp/prepared.qcow2" "$scenario.qcow2"
  boot "$tmp/$scenario.qcow2" "$scenario" "$port"
  guest 'umask 077; cat > product.tar.gz' < product.tar.gz
  guest 'umask 077; cat > rocky-vm-guest.sh' < "$repo/scripts/ci/rocky-vm-guest.sh"
  guest "sudo /usr/bin/bash /home/rocky/rocky-vm-guest.sh $scenario $archive_hash"
  stop_vm
  rm -- "$scenario.qcow2"
  [[ "$(sha256sum prepared.qcow2 | cut -d' ' -f1)" == "$prepared_hash" ]]
  port=$((port + 1))
done
printf 'PASS: full Rocky lifecycle and native checks in %s seconds\n' "$((SECONDS-started))" |
  tee -a "$GITHUB_STEP_SUMMARY"
