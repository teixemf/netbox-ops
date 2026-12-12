#!/usr/bin/env bash
# Packages and upstream source are prepared without NetBox credentials.
# Provisioning and all product execution occur only in independent overlays.
# Emit only fixed labels, numeric results and validated package identities.
RPM_NEVRA='%{NAME}-%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}'
RPM_RECEIPT="%{NAME}|$RPM_NEVRA|%{RSAHEADER:pgpsig}\n"
ROCKY_RPM_KEY_ID=702d426d350d275d
RPM_NEVRA_PATTERN='^[a-zA-Z0-9_.+~^-]+-[0-9]+:[a-zA-Z0-9_.+~^-]+\.(x86_64|noarch)$'
RPM_CACHE_LIMIT=512

valid_rpm_nevra() {
  [[ ${#1} -le 200 && "$1" =~ $RPM_NEVRA_PATTERN ]]
}

rpm_file_label() {
  local name=${1##*/}
  if [[ ${#name} -le 200 && "$name" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.+~^-]*\.rpm$ ]]; then
    printf '%s' "$name"
  else
    printf '%s' 'unavailable'
  fi
}

rpm_check() {
  local label=$1 rc
  shift
  if "$@"; then rc=0; else rc=$?; fi
  printf 'RPM check=%s rc=%s\n' "$label" "$rc" >&3
  return "$rc"
}

rpm_selinux_type() {
  local context=$1
  if [[ "$context" =~ ^[[:alnum:]_]+:[[:alnum:]_]+:([a-z][a-z0-9_]{0,62}_t):[^[:space:]]+$ ]]; then
    printf '%s' "${BASH_REMATCH[1]}"
  elif [[ -z "$context" || "$context" == '?' ]]; then
    printf '%s' unavailable
  else
    printf '%s' unrecognized
  fi
}

rpm_init_path() {
  local target=$1 path=$2 attributes fs context
  attributes=$(stat -Lc '%u:%g:%a' -- "$path" 2>/dev/null) || attributes=unavailable
  fs=$(stat -f -c '%T' -- "$path" 2>/dev/null) || fs=unavailable
  context=$(stat -Lc '%C' -- "$path" 2>/dev/null) || context=
  if [[ "$attributes" != unavailable && ! "$attributes" =~ ^[0-9]{1,10}:[0-9]{1,10}:[0-7]{3,4}$ ]]; then
    attributes=unrecognized
  fi
  case "$fs" in
    tmpfs|xfs|ext2/ext3|btrfs|overlayfs|unavailable) ;;
    *) fs=unrecognized ;;
  esac
  printf 'RPM init-path target=%s uid-gid-mode=%s fs=%s selinux-type=%s\n' \
    "$target" "$attributes" "$fs" "$(rpm_selinux_type "$context")" >&3
}

rpm_init_context() {
  local backend context enforcing
  backend=$(rpm --dbpath "$work/rpmdb" --eval '%{_db_backend}' 2>/dev/null) || backend=
  case "$backend" in
    sqlite|bdb|bdb_ro|ndb|lmdb) ;;
    '') backend=unavailable ;;
    *) backend=unrecognized ;;
  esac
  context=$(id -Z 2>/dev/null) || context=
  enforcing=$(getenforce 2>/dev/null) || enforcing=unavailable
  case "$enforcing" in Enforcing|Permissive|Disabled|unavailable) ;; *) enforcing=unrecognized ;; esac
  printf 'RPM init-context backend=%s mode=%s caller-type=%s\n' \
    "$backend" "$enforcing" "$(rpm_selinux_type "$context")" >&3
  rpm_init_path run /run
  rpm_init_path work "$work"
  rpm_init_path isolated-db "$work/rpmdb"
  rpm_init_path rpm-executable /usr/bin/rpm
  rpm_init_path stock-db /var/lib/rpm
}

rpm_init_stderr() {
  local input size category
  if ! size=$(stat -c '%s' -- "$work/rpm-init.stderr" 2>/dev/null) || [[ ! "$size" =~ ^[0-9]{1,14}$ ]]; then
    category=unavailable
  elif (( size > 8192 )); then
    category=oversize
  elif ! input=$(head -c 8192 -- "$work/rpm-init.stderr" 2>/dev/null); then
    category=unavailable
  elif [[ -z "$input" ]]; then
    category=empty
  elif [[ "$input" == *'transaction lock'* && "$input" == *'Permission denied'* ]]; then
    category=lock-permission-denied
  elif [[ "$input" == *'Permission denied'* || "$input" == *'Operation not permitted'* ]]; then
    category=permission-denied
  elif [[ "$input" == *'Read-only file system'* ]]; then
    category=read-only-filesystem
  elif [[ "$input" == *'No space left on device'* || "$input" == *'database or disk is full'* ]]; then
    category=storage-exhausted
  elif [[ "$input" == *'Resource temporarily unavailable'* || "$input" == *'database is locked'* ]]; then
    category=lock-unavailable
  elif [[ "$input" == *'transaction lock'* ]]; then
    category=transaction-lock
  elif [[ "$input" == *'cannot open Packages database'* || "$input" == *'unable to open database file'* ]]; then
    category=database-open
  elif [[ "$input" == *'sqlite failure'* || "$input" == *'unsupported database backend'* ]]; then
    category=backend-error
  else
    category=unrecognized
  fi
  printf 'RPM init-stderr category=%s\n' "$category" >&3
}

rpm_init_audit_match() {
  local source=$1 input=$2 pid=$3 record subject object target class operation
  while IFS= read -r record; do
    [[ "$record" =~ avc:[[:space:]]+denied[[:space:]]+\{[[:space:]]+([a-z_]+)[[:space:]] ]] || continue
    operation=${BASH_REMATCH[1]}
    case "$operation" in
      add_name|create|getattr|lock|open|read|search|setattr|write) ;;
      *) operation=unrecognized ;;
    esac
    [[ "$record" =~ [[:space:]]pid=$pid([[:space:]]|$) &&
       "$record" =~ [[:space:]]comm=\"rpm(db)?\"([[:space:]]|$) &&
       "$record" =~ [[:space:]]permissive=0([[:space:]]|$) ]] || continue
    case "$record" in
      *' name=".rpm.lock"'*) target=transaction-lock ;;
      *' name="rpmdb"'*|*" path=\"$work/rpmdb\""*) target=isolated-db ;;
      *" name=\"${work##*/}\""*) target=work-parent ;;
      *' name="rpmdb.sqlite"'*|*' name="rpmdb.sqlite-wal"'*|*' name="rpmdb.sqlite-shm"'*|*' name="Packages"'*)
        target=database-file ;;
      *) continue ;;
    esac
    [[ "$record" =~ [[:space:]]scontext=([^[:space:]]+) ]] || continue
    subject=$(rpm_selinux_type "${BASH_REMATCH[1]}")
    [[ "$record" =~ [[:space:]]tcontext=([^[:space:]]+) ]] || continue
    object=$(rpm_selinux_type "${BASH_REMATCH[1]}")
    [[ "$record" =~ [[:space:]]tclass=(file|dir)([[:space:]]|$) ]] || continue
    class=${BASH_REMATCH[1]}
    printf 'RPM init-audit status=enforcing-denial source=%s target=%s class=%s first-op=%s subject-type=%s object-type=%s\n' \
      "$source" "$target" "$class" "$operation" "$subject" "$object" >&3
    return 0
  done <<< "$input"
  return 1
}

rpm_init_audit() {
  local LC_ALL=C pid input rc status=unavailable
  if ! read -r pid < "$work/rpm-init.pid" || [[ ! "$pid" =~ ^[1-9][0-9]{0,9}$ ]]; then
    printf 'RPM init-audit status=unavailable source=pid\n' >&3
    return
  fi
  # Read only existing records, filter by the init process, and cap input.
  if command -v ausearch >/dev/null; then
    rc=0
    input=$(timeout 4s ausearch --input-logs -m AVC,USER_AVC -p "$pid" -ts recent --raw 2>/dev/null | head -c 8193) || rc=$?
    if (( ${#input} == 8193 )); then
      printf 'RPM init-audit status=oversize source=audit\n' >&3
      return
    fi
    if rpm_init_audit_match audit "$input" "$pid"; then return; fi
    if (( rc == 0 )); then status=no-matching-record; fi
  fi
  if command -v journalctl >/dev/null; then
    rc=0
    input=$(timeout 4s journalctl -k -b --no-pager -q -n 16 -o cat \
      --grep "avc:.*denied.*pid=$pid([[:space:]]|$)" 2>/dev/null | head -c 8193) || rc=$?
    if (( ${#input} == 8193 )); then
      printf 'RPM init-audit status=oversize source=kernel-journal\n' >&3
      return
    fi
    if rpm_init_audit_match kernel-journal "$input" "$pid"; then return; fi
    if (( rc == 0 )); then status=no-matching-record; fi
  fi
  printf 'RPM init-audit status=%s\n' "$status" >&3
}

rpm_init_command() (
  printf '%s\n' "$BASHPID" > "$work/rpm-init.pid" || true
  if exec 2> "$work/rpm-init.stderr"; then :; fi
  exec rpm --dbpath "$work/rpmdb" --initdb
)

rpm_init_database() {
  local rc
  rpm_init_context
  if rpm_check db-init rpm_init_command; then
    return 0
  else
    rc=$?
  fi
  rpm_init_stderr
  rpm_init_audit
  return "$rc"
}

rpm_verify_file() {
  local file=$1 rc=0 state label
  local accepted='RSA/[^,]+ Signature, key ID 350d275d: OK$'
  label=$(rpm_file_label "$file")
  stage=independent-rpm-file-verification
  rpmkeys --dbpath "$work/rpmdb" --checksig --verbose "$file" \
    > "$work/signature" 2> "$work/signature-error" || rc=$?

  # Keep the original success predicate on rpmkeys stdout and require rc=0.
  # The broader matches below only classify a refusal.
  if (( rc == 0 )) && grep -Eiq "$accepted" "$work/signature"; then
    return 0
  fi
  if grep -Eiq 'digest.*: (BAD|NOT OK)' "$work/signature" "$work/signature-error"; then
    state=digest-failure
  elif grep -Eiq 'Signature.*: (NOKEY|NOTTRUSTED)' "$work/signature" "$work/signature-error"; then
    state=key-unavailable-or-untrusted
  elif grep -Eiq 'Signature.*: (BAD|NOT OK)' "$work/signature" "$work/signature-error"; then
    state=signature-failure
  elif grep -Eiq "$accepted" "$work/signature"; then
    state=verifier-exit-failure
  elif grep -Eiq "$accepted" "$work/signature-error"; then
    state=signature-on-stderr
  elif grep -Eiq 'Signature, key ID (702d426d)?350d275d: OK$' "$work/signature" "$work/signature-error"; then
    state=approved-key-output-format
  elif grep -Eiq 'Signature, key ID [a-f0-9]+: OK$' "$work/signature" "$work/signature-error"; then
    state=unapproved-key-id
  else
    state=signature-output-unrecognized
  fi
  printf 'RPM check=verify-file result=%s rc=%s file=%s\n' "$state" "$rc" "$label" >&3
  return 1
}

rpm_cache_receipts() {
  local file nevra rc
  local -a rpms
  stage=independent-rpm-cache-directory
  if [[ ! -d "$work/cache" ]]; then
    printf 'RPM check=cache result=missing-directory\n' >&3
    return 1
  fi
  stage=independent-rpm-cache-scan
  rpm_check cache-scan find "$work/cache" -type f -name '*.rpm' -print0 > "$work/rpm-cache-list"
  mapfile -d '' -n "$(( RPM_CACHE_LIMIT + 1 ))" -t rpms < "$work/rpm-cache-list"
  stage=independent-rpm-cache-count
  if (( ${#rpms[@]} == 0 || ${#rpms[@]} > RPM_CACHE_LIMIT )); then
    printf 'RPM check=cache result=count-out-of-range count=%s max=%s\n' "${#rpms[@]}" "$RPM_CACHE_LIMIT" >&3
    return 1
  fi
  printf 'RPM check=cache result=present count=%s\n' "${#rpms[@]}" >&3
  : > "$work/verified-rpm-nevras"
  for file in "${rpms[@]}"; do
    rpm_verify_file "$file"
    stage=independent-rpm-cache-identity
    rc=0
    nevra=$(rpm --dbpath "$work/rpmdb" -qp --qf "$RPM_NEVRA" "$file") || rc=$?
    if [[ "$rc" != 0 ]] || ! valid_rpm_nevra "$nevra"; then
      printf 'RPM check=cache-identity result=unverified rc=%s file=%s\n' "$rc" "$(rpm_file_label "$file")" >&3
      return 1
    fi
    printf '%s\n' "$nevra" >> "$work/verified-rpm-nevras"
  done
  printf 'RPM check=verify-cache result=verified count=%s\n' "${#rpms[@]}" >&3
}

rpm_receipt() {
  local name line actual nevra signature rc origin state
  local cached=0 from_image=0
  for name in "${package_names[@]}"; do
    stage=independent-rpm-installed-query
    rc=0
    line=$(rpm -q --qf "$RPM_RECEIPT" "$name") || rc=$?
    if [[ "$rc" != 0 ]]; then
      printf 'RPM check=installed-query result=failed rc=%s package=%s\n' "$rc" "$name" >&3
      return 1
    fi
    stage=independent-rpm-installed-identity
    IFS='|' read -r actual nevra signature <<< "$line"
    if [[ "$line" == *$'\n'* || "$actual" != "$name" || "$nevra" != "$name-"*
          || "$signature" == *'|'* ]] || ! valid_rpm_nevra "$nevra"; then
      printf 'RPM check=installed-identity result=malformed-or-ambiguous package=%s\n' "$name" >&3
      return 1
    fi
    stage=independent-rpm-installed-signature
    if [[ "${signature,,}" != *"key id $ROCKY_RPM_KEY_ID" ]]; then
      case "${signature,,}" in
        ''|'(none)') state=signature-field-missing ;;
        *'key id '*) state=unapproved-key-id ;;
        *) state=signature-field-unrecognized ;;
      esac
      printf 'RPM check=installed-signature result=%s nevra=%s\n' "$state" "$nevra" >&3
      return 1
    fi
    stage=independent-rpm-installed-coverage
    if grep -Fqx -- "$nevra" "$work/verified-rpm-nevras"; then
      origin=verified-cache
      cached=$((cached + 1))
    elif grep -Fqx -- "$line" "$work/image-rpm-receipts"; then
      origin=verified-image
      from_image=$((from_image + 1))
    else
      printf 'RPM check=installed-coverage result=unaccounted nevra=%s\n' "$nevra" >&3
      return 1
    fi
    printf 'RPM nevra=%s key-id=%s evidence=%s\n' "$nevra" "$ROCKY_RPM_KEY_ID" "$origin" >&3
  done
  printf 'RPM check=installed-coverage result=verified cached=%s from-image=%s\n' "$cached" "$from_image" >&3
}

# Permit offline shell fixtures to load the checks without starting a guest.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
  return 0
fi

set -Eeuo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C.UTF-8
umask 077
stage=guard
mode=${1:-}
input_digest=${2:-}
fail() { printf 'FAIL: Rocky guest / %s\n' "$stage" >&3; exit 1; }
exec 3>&1
trap fail ERR
[[ "$#" == 2 && "$input_digest" =~ ^[0-9a-f]{64}$ && $EUID == 0 ]]
case "$mode" in prepare|external|hybrid) ;; *) fail ;; esac
. /etc/os-release
[[ "$ID" == rocky && "$VERSION_ID" == 9.9 && $(uname -m) == x86_64 ]]
case "$(systemd-detect-virt --vm)" in qemu|kvm) ;; *) fail ;; esac
[[ "$(hostname -s)" == "rocky-ci-$mode" && $(getenforce) == Enforcing ]]
[[ "${GH_TOKEN:-}${GITHUB_TOKEN:-}${SSH_AUTH_SOCK:-}" == '' ]]
[[ ! -e /run/netbox-ops-ci-e2e && ! -e /var/tmp/rocky-ci-runtime && ! -e /opt/netbox-ops ]]
# Only fixed assertions and validated package/service identities use fd 3.
work=$(mktemp -d /run/rocky-ci.XXXXXXXX)
trap 'rm -rf -- "$work"' EXIT
exec >"$work/detail" 2>&1
netbox=/opt/netbox
netbox_commit=251458b89a5eb2f5fe0d20ecd1140ba08f141a9c
python=/usr/bin/python3.12
configuration=$netbox/netbox/netbox/configuration.py
package_names=(postgresql postgresql-server postgresql-contrib libpq-devel
  python3.12 python3.12-pip python3.12-devel gcc make redhat-rpm-config
  openldap-devel cyrus-sasl-devel openssl-devel libffi-devel libxml2-devel
  libxslt-devel zlib-devel redis nginx git openssl policycoreutils-python-utils)
psql_admin=(runuser -u postgres -- /usr/bin/psql -Xw -v ON_ERROR_STOP=1 -h /var/run/postgresql)

if [[ "$mode" == prepare ]]; then
  stage=repository-signature-key
  [[ ! -e "$netbox" && ! -e /etc/netbox-ops ]]
  rpm_version=$(rpm --version 2>/dev/null || true)
  if [[ "$rpm_version" =~ ^RPM\ version\ ([0-9]{1,3}(\.[0-9]{1,3}){1,4})$ ]]; then
    printf 'RPM version=%s\n' "${BASH_REMATCH[1]}" >&3
  else
    printf 'RPM version=unavailable\n' >&3
  fi
  # The host authenticated the image before boot. Preserve only pre-DNF
  # receipts so an installed package absent from the cache has a provenance check.
  stage=independent-rpm-image-inventory
  rpm_check image-inventory rpm -qa --qf "$RPM_RECEIPT" > "$work/image-rpm-receipts"
  if [[ ! -s "$work/image-rpm-receipts" ]]; then
    printf 'RPM check=image-inventory result=empty\n' >&3
    fail
  fi
  stage=repository-signature-key
  printf '%s  %s\n' "$input_digest" /home/rocky/rocky-release-key.asc | sha256sum -c -
  install -m 0644 /home/rocky/rocky-release-key.asc "$work/rocky-release-key.asc"
  install -d -m 0700 "$work/repos" "$work/rpmdb"
  for repo in BaseOS AppStream CRB; do
    cat > "$work/repos/$repo.repo" <<REPO
[rocky-ci-$repo]
name=Rocky Linux 9 $repo
baseurl=https://download.rockylinux.org/pub/rocky/9/$repo/x86_64/os/
enabled=1
gpgcheck=1
repo_gpgcheck=1
gpgkey=file://$work/rocky-release-key.asc
sslverify=1
skip_if_unavailable=0
REPO
  done
  dnf_ci=(dnf -y --setopt="reposdir=$work/repos" --setopt="cachedir=$work/cache"
    --setopt=gpgcheck=1 --setopt=localpkg_gpgcheck=1 --setopt=keepcache=1
    --setopt=plugins=0 --setopt=retries=0 --setopt=timeout=30 --setopt=install_weak_deps=False)
  for repo in BaseOS AppStream CRB; do
    stage="signed-repository-$repo"
    timeout --kill-after=10s 120 "${dnf_ci[@]}" --disablerepo='*' --enablerepo="rocky-ci-$repo" makecache
    printf 'PASS: signed repository metadata %s\n' "$repo" >&3
  done
  stage=postgresql-16-module
  timeout --kill-after=10s 180 "${dnf_ci[@]}" module enable postgresql:16
  timeout --kill-after=10s 60 "${dnf_ci[@]}" module list --enabled postgresql |
    grep -Eq '^postgresql[[:space:]]+16[[:space:]].*\[e\]'
  stage=signed-rpm-install
  timeout --kill-after=10s 400 "${dnf_ci[@]}" install "${package_names[@]}"
  stage=independent-rpm-db-init
  rpm_init_database
  stage=independent-rpm-key-import
  rpm_check key-import rpmkeys --dbpath "$work/rpmdb" --import "$work/rocky-release-key.asc"
  rpm_cache_receipts
  rpm_receipt
  stage=prepared-source-and-tools
  "$python" -I -c 'import sys; assert sys.version_info[:2] == (3, 12); print(sys.version.split()[0])' >&3
  /usr/bin/gcc -dumpfullversion | grep -Ex '[0-9]+(\.[0-9]+)+$' >&3
  /usr/bin/psql --version | grep -Ex 'psql \(PostgreSQL\) 16\.[0-9]+.*' >&3
  /usr/bin/pg_dump --version | grep -Ex 'pg_dump \(PostgreSQL\) 16\.[0-9]+.*' >&3
  /usr/sbin/nginx -v 2>&1 | grep -Ex 'nginx version: nginx/[0-9]+(\.[0-9]+)+' >&3
  /usr/bin/redis-server --version | grep -Eo '^Redis server v=[0-9]+(\.[0-9]+)+' >&3
  useradd --system --user-group --home-dir /opt/netbox --shell /sbin/nologin netbox
  (
    umask 022
    timeout --kill-after=10s 180 git clone --quiet --depth 1 --branch v4.7.2 \
      https://github.com/netbox-community/netbox.git "$netbox"
  )
  [[ $(git -C "$netbox" rev-parse HEAD) == "$netbox_commit" ]]
  [[ $(git -C "$netbox" describe --tags --exact-match) == v4.7.2 ]]
  [[ $(git -C "$netbox" remote get-url origin) == https://github.com/netbox-community/netbox.git ]]
  echo "PASS: verified NetBox v4.7.2 commit $netbox_commit" >&3
  stage=prepared-netbox-dependencies
  printf '%s\n' 'pymdown-extensions==12.1' > "$work/source-constraints.txt"
  printf '%s\n' 'netbox-inventory==2.7.0' 'tomli-w==1.2.0' '# preserve local intent' \
    'Django==6.1.1' > "$netbox/local_requirements.txt"
  printf '%s\n' 'netbox-inventory==2.7.0 --hash=sha256:a49dc2f5996a07729e337be5a1def94f53ba9128b33959bbcf8625762d8dd92e' > "$work/plugin.txt"
  timeout --kill-after=10s 60 "$python" -I -m pip --isolated download --no-input \
    --index-url https://pypi.org/simple --require-hashes --no-deps --only-binary=:all: \
    --no-cache-dir --retries 0 --dest "$work/wheels" -r "$work/plugin.txt"
  (
    umask 022
    cd "$netbox"
    PIP_CONSTRAINT="$work/source-constraints.txt" PIP_FIND_LINKS="$work/wheels" PYTHON="$python" \
      timeout --kill-after=10s 620 bash ./upgrade.sh --readonly
    timeout --kill-after=10s 60 "$netbox/venv/bin/python" -I -m pip --isolated install \
      --no-input --no-index --no-deps --force-reinstall --require-hashes \
      --find-links "$work/wheels" -r "$work/plugin.txt"
  )
  "$netbox/venv/bin/python" -I -m pip check
  stage=prepare-sanitize
  [[ ! -e "$configuration" && ! -e /var/lib/pgsql/data/PG_VERSION ]]
  [[ ! -e /var/lib/netbox-ops && ! -e /etc/netbox-ops && ! -e /opt/netbox-ops ]]
  install -D -m 0400 /dev/null /var/lib/rocky-ci/prepared
  printf '%s\n' rocky-ci-prepared > /var/lib/rocky-ci/prepared
  rm -f /home/rocky/rocky-vm-guest.sh /home/rocky/rocky-release-key.asc
  cloud-init clean --logs --seed --machine-id
  rm -rf /home/rocky/.ssh /root/.ssh
  rm -f /etc/ssh/ssh_host_*
  [[ ! -e /home/rocky/.ssh && -z $(find /etc/ssh -maxdepth 1 -name 'ssh_host_*' -print -quit) ]]
  sync
  echo 'PASS: prepared Rocky guest contains no runtime credentials, checkout or boot SSH keys' >&3
  exit
fi

stage=overlay-isolation
[[ $(stat -c '%u:%a' /var/lib/rocky-ci/prepared) == 0:400 ]]
[[ $(cat /var/lib/rocky-ci/prepared) == rocky-ci-prepared ]]
[[ ! -e "$configuration" && ! -e /var/lib/pgsql/data/PG_VERSION && ! -e /etc/netbox-ops ]]
[[ $(git -C "$netbox" rev-parse HEAD) == "$netbox_commit" ]]
touch /var/tmp/rocky-ci-runtime
install -m 0400 /dev/null /run/netbox-ops-ci-e2e
printf '%s\n' netbox-ci-e2e > /run/netbox-ops-ci-e2e
printf '%s  %s\n' "$input_digest" /home/rocky/product.tar.gz | sha256sum -c -
install -d -o root -g root -m 0755 /opt/netbox-ops
tar --no-same-owner -xzf /home/rocky/product.tar.gz -C /opt/netbox-ops
rm -f /home/rocky/product.tar.gz /home/rocky/rocky-vm-guest.sh
[[ -z $(find /opt/netbox-ops \( ! -uid 0 -o -perm /022 -o -type l \) -print -quit) ]]
[[ ! -e /opt/netbox-ops/.git && ! -e /opt/netbox-ops/venv ]]
echo 'PASS: clean independent overlay, verified root-owned checkout archive' >&3

stage=postgresql-socket-and-label
/usr/bin/postgresql-setup --initdb
pgdata=/var/lib/pgsql/data
cat >> "$pgdata/postgresql.conf" <<'POSTGRES'
listen_addresses = '127.0.0.1'
port = 5432
unix_socket_directories = '/var/run/postgresql'
password_encryption = 'scram-sha-256'
POSTGRES
cat > "$pgdata/pg_hba.conf" <<'HBA'
local all postgres             peer
host  netbox netbox 127.0.0.1/32 scram-sha-256
HBA
restorecon -RF "$pgdata"
systemctl start postgresql.service
[[ $(stat -c '%U:%G' /var/run/postgresql/.s.PGSQL.5432) == postgres:postgres ]]
[[ $(stat -c '%C' /var/run/postgresql/.s.PGSQL.5432) == *:postgresql_var_run_t:* ]]
[[ $(stat -c '%C' "$pgdata") == *:postgresql_db_t:* ]]
[[ $("${psql_admin[@]}" -d postgres -Atc "SELECT current_setting('server_version_num')::int / 10000") == 16 ]]
[[ $(systemctl show -p User --value postgresql.service) == postgres ]]
echo 'PASS: PostgreSQL 16 unit, postgres peer role, and SELinux-labelled local socket' >&3

stage=redis-nginx-selinux
# The stock relay boolean allows the audited proxy role to reach the policy's
# existing http_port_t destination 8008. Refuse broader network access.
getsebool httpd_can_network_connect | grep -qx 'httpd_can_network_connect --> off'
semanage port -l | awk '$1=="http_port_t" && $2=="tcp" {gsub(/,/, ""); for(i=3;i<=NF;i++) if($i==8008) ok=1} END{exit !ok}'
setsebool httpd_can_network_relay on
cat > /etc/nginx/nginx.conf <<'NGINX'
user nginx;
worker_processes 1;
error_log /var/log/nginx/error.log;
pid /run/nginx.pid;
events {}
http {
    access_log off;
    server {
        listen 127.0.0.1:80;
        server_name localhost;
        location / {
            proxy_pass http://127.0.0.1:8008;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Proto $scheme;
        }
    }
}
NGINX
chmod 0644 /etc/nginx/nginx.conf
restorecon /etc/nginx/nginx.conf
nginx -t
systemctl start redis.service nginx.service
[[ $(redis-cli -h 127.0.0.1 ping) == PONG ]]
[[ "$(getenforce)" == Enforcing ]]
for unit_type in postgresql:postgresql_t redis:redis_t nginx:httpd_t; do
  unit=${unit_type%%:*}
  domain=${unit_type#*:}
  pid=$(systemctl show -p MainPID --value "$unit.service")
  [[ "$pid" =~ ^[1-9][0-9]*$ ]]
  [[ $(ps -p "$pid" -o label=) == *":$domain:"* ]]
  printf 'PASS: %s.service in SELinux domain %s\n' "$unit" "$domain" >&3
done

stage=overlay-credentials-and-netbox
# Send credentials over protected stdin. Do not pass them as process arguments.
password=$(openssl rand -hex 24)
secret=$(openssl rand -hex 32)
pepper=$(openssl rand -hex 32)
printf "CREATE ROLE netbox LOGIN PASSWORD '%s';\nCREATE DATABASE netbox OWNER netbox;\n" "$password" |
  "${psql_admin[@]}" -d postgres
"${psql_admin[@]}" -d postgres -Atc "SELECT rolcanlogin AND NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolreplication OR rolbypassrls) FROM pg_roles WHERE rolname='netbox'" |
  grep -qx t
"${psql_admin[@]}" -d postgres -Atc "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='netbox'" |
  grep -qx netbox
"${psql_admin[@]}" -d netbox -c 'CREATE EXTENSION IF NOT EXISTS ltree WITH SCHEMA public'
echo 'PASS: disposable NetBox database owned by its non-administrative login role' >&3
cat > "$configuration" <<CONFIG
ALLOWED_HOSTS = ['localhost', '127.0.0.1']
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'netbox', 'USER': 'netbox', 'PASSWORD': '$password',
        'HOST': '127.0.0.1', 'PORT': '5432', 'CONN_MAX_AGE': 300,
    },
}
REDIS = {
    'tasks': {'HOST': '127.0.0.1', 'PORT': 6379, 'USERNAME': '', 'PASSWORD': '', 'DATABASE': 0, 'SSL': False},
    'caching': {'HOST': '127.0.0.1', 'PORT': 6379, 'USERNAME': '', 'PASSWORD': '', 'DATABASE': 1, 'SSL': False},
}
SECRET_KEY = '$secret'
API_TOKEN_PEPPERS = {1: '$pepper'}
PLUGINS = ['netbox_inventory']
LOGIN_REQUIRED = False
CONFIG
unset password secret pepper
install -d -o netbox -g netbox -m 0755 "$netbox/netbox/"{media,reports,scripts}
chown root:netbox "$configuration"
chmod 0640 "$configuration"
cat > "$netbox/gunicorn.py" <<'PY'
bind = '127.0.0.1:8008'
workers = 2
PY
chmod 0644 "$netbox/gunicorn.py"
for unit in netbox netbox-rq; do
  install -m 0644 "$netbox/contrib/$unit.service" "/etc/systemd/system/$unit.service"
done
restorecon -RF /opt/netbox /etc/systemd/system
systemctl daemon-reload
stage=source-schema-and-plugin
(
  umask 022
  cd "$netbox"
  timeout --kill-after=10s 300 "$netbox/venv/bin/python" netbox/manage.py migrate --noinput
  timeout --kill-after=10s 180 "$netbox/venv/bin/python" netbox/manage.py collectstatic --no-input
)
"$netbox/venv/bin/python" -I -c '
from importlib.metadata import version
assert version("netbox-inventory") == "2.7.0"
'
systemctl start netbox.service netbox-rq.service
for unit in netbox netbox-rq; do
  username=$(systemctl show -p User --value "$unit.service")
  pid=$(systemctl show -p MainPID --value "$unit.service")
  [[ "$username" == netbox && "$pid" =~ ^[1-9][0-9]*$ && $(ps -p "$pid" -o user=) == netbox ]]
  printf 'PASS: live %s.service running as %s\n' "$unit" "$username" >&3
done
stage=product-install
timeout --kill-after=10s 300 env PYTHON_BIN="$python" bash /opt/netbox-ops/install.sh
"$python" -I -B - <<'PY'
import sys
sys.path.insert(0, '/opt/netbox-ops')
from netbox_ops.config import load_config
from netbox_ops.platform import detect_platform
host = detect_platform()
assert (host.distro, host.family, host.version) == ('rocky', 'rhel', '9.9')
cfg = load_config()
for name in ('postgresql', 'redis', 'nginx', 'netbox', 'netbox-rq'):
    assert cfg.units[name] == f'{name}.service'
assert cfg.migration_environment is None
PY

stage=real-migration-lifecycle
(
  umask 022
  timeout --kill-after=10s 1200 "$python" -I -B \
    /opt/netbox-ops/scripts/ci/migration-environment-e2e.py "$mode" --rocky
) >&3
if [[ "$mode" == external ]]; then
  stage=native-boundaries
  timeout --kill-after=10s 900 "$python" -I -B /opt/netbox-ops/scripts/ci/rocky-native-boundaries.py >&3
fi
stage=final-enforcement
[[ $(getenforce) == Enforcing ]]
getsebool httpd_can_network_connect | grep -qx 'httpd_can_network_connect --> off'
printf 'PASS: Rocky %s, SELinux enforcing throughout fixture\n' "$mode" >&3
