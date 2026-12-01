#!/bin/bash
set -Eeuo pipefail

base=61eb3282b5567f0b6946b397f5681fc3e4e58c1c
runtime=/opt/botmax-pilot
pilot=/srv/botmax-pilot
cabinet=/var/lib/botmax-pilot-cabinet
ops=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
source_tree=$(CDPATH= cd -- "$ops/../../.." && pwd)
group=botmax-pilot-ipc
stage=preflight
build_home=
trap 'rc=$?; if [[ -n $build_home ]]; then rm -rf -- "$build_home"; fi; if (( rc )); then printf "FAIL %s\n" "$stage" >&2; fi' EXIT

fail() { printf '%s\n' "$*" >&2; exit 1; }
ok() { printf 'PASS %s\n' "$stage"; }
available_mib() { df -PM "$1" | awk 'NR==2 {gsub("M","",$4); print $4}'; }

[[ $# == 1 && $1 == --isolated-host ]] || fail 'Usage: prepare.sh --isolated-host (as root on a fresh test VM)'
[[ $EUID == 0 ]] || fail 'Root required on the isolated rehearsal host'
case "$(hostname -s)" in landinavn|landinavn-*) fail 'Production host name refused';; esac
[[ ! -e /root/Bot-Max ]] || fail 'Production checkout detected'
[[ $(cat /proc/1/comm) == systemd ]] || fail 'A booted systemd host is required'
for path in /.env /opt/.env; do
    [[ ! -e $path && ! -L $path ]] || fail "Unexpected dotenv near the pilot runtime: $path"
done
if systemctl is-active --quiet botmax.service; then fail 'An active Bot-Max service was found'; fi
. /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 ]] || fail 'Use Ubuntu Server 24.04 LTS'
[[ $(uname -m) == x86_64 || $(uname -m) == aarch64 ]] || fail 'Use x86_64 or aarch64'
[[ $(nproc) -ge 2 ]] || fail 'Assign at least 2 vCPU'
[[ $(awk '/MemTotal/ {print $2}' /proc/meminfo) -ge 1835008 ]] || fail 'Assign at least 2 GiB RAM to the VM'
for dir in /opt /srv /var/lib /var/tmp; do
    [[ $(available_mib "$dir") -ge 10240 ]] || fail "Keep 10 GiB free on the filesystem for $dir"
done
for binary in git python3 node npm openssl setfacl runuser ip ss sqlite3 curl \
              systemd-analyze systemd-tmpfiles flock ffmpeg useradd groupadd; do
    command -v "$binary" >/dev/null || fail "Missing command: $binary"
done
[[ -x /usr/lib/systemd/systemd-socket-proxyd ]] || fail 'Missing systemd-socket-proxyd'
python3 -c 'import sys, venv, sqlite3; assert sys.version_info[:2]==(3,12) and sqlite3.sqlite_version_info>=(3,37)'
node -e 'const [major, minor]=process.versions.node.split(".").map(Number); if (!(major===24 || (major===22 && minor>=12))) process.exit(1)'
for path in "$runtime" "$pilot" "$cabinet" /run/botmax-pilot /run/netns/botmax-pilot; do
    [[ ! -e $path && ! -L $path ]] || fail "Path already in use: $path"
done
for unit in "$ops"/units/*; do
    name=${unit##*/}
    [[ $(systemctl show -p LoadState --value "$name") == not-found ]] || fail "Unit already exists: $name"
done
for role in auth max web; do
    if getent passwd "botmax-pilot-$role" >/dev/null; then fail "User already exists: botmax-pilot-$role"; fi
done
if getent group "$group" >/dev/null; then fail "Group already exists: $group"; fi
[[ -z $(ss -H -ltn '( sport = :4173 or sport = :4186 or sport = :4187 or sport = :4287 )') ]] ||
    fail 'A reserved pilot TCP port is in use'
[[ $(git -c safe.directory="$source_tree" -C "$source_tree" rev-parse --show-toplevel) == "$source_tree" ]] ||
    fail 'Run this script from the deployment checkout'
git -c safe.directory="$source_tree" -C "$source_tree" merge-base --is-ancestor "$base" HEAD ||
    fail "Checkout must descend from the fixed pilot revision $base"
[[ -z $(git -c safe.directory="$source_tree" -C "$source_tree" status --porcelain --untracked-files=no) ]] || fail 'Commit the deployment checkout first'
changes=$(git -c safe.directory="$source_tree" -C "$source_tree" diff --name-only "$base" HEAD)
while IFS= read -r changed; do
    case "$changed" in ''|ops/closed-pilot/deploy/*|docs/payment-core-pilot-deployment.md) ;;
        *) fail "Change outside deployment scope: $changed";;
    esac
done <<< "$changes"
stage=network_preflight
probe="botmax-preflight-$$"
ip netns add "$probe"
if ! ip -n "$probe" link set lo up; then ip netns del "$probe"; fail 'Cannot prepare loopback'; fi
ip netns del "$probe"
printf 'PASS preflight\n'
ok

stage=identities
groupadd --system "$group"
for role in auth max web; do
    useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin \
        --gid "$group" "botmax-pilot-$role"
done
ok

stage=runtime
install -d -m 0755 "$runtime" "$runtime/bin" "$runtime/app"
git -c safe.directory="$source_tree" -C "$source_tree" archive HEAD | tar -x -C "$runtime/app"
install -m 0755 "$(readlink -f "$(command -v node)")" "$runtime/bin/node"
build_home=$(mktemp -d /var/tmp/botmax-pilot-build.XXXXXXXX)
chown botmax-pilot-web:"$group" "$build_home"
install -d -m 0755 -o botmax-pilot-web -g "$group" "$runtime/venv"
chown -hR botmax-pilot-web:"$group" "$runtime/app"
build() {
    runuser -u botmax-pilot-web -- env -i \
        PATH="$runtime/bin:$(dirname "$(command -v npm)"):/usr/bin:/bin" HOME="$build_home" LANG=C.UTF-8 "$@"
}
build python3 -m venv "$runtime/venv"
python="$runtime/venv/bin/python"
build "$python" -m pip --isolated install --disable-pip-version-check --only-binary=:all: --no-deps \
    -r "$runtime/app/ops/closed-pilot/deploy/requirements.lock"
build "$python" -m pip check
( cd "$runtime/app"; build "$python" -m payment_receipts.split --help >/dev/null )
( cd "$runtime/app/web"; build npm ci --ignore-scripts --no-audit --no-fund; build npm run build )
chown -hR root:root "$runtime"
chmod -R a+rX,go-w "$runtime"
git -c safe.directory="$source_tree" -C "$source_tree" rev-parse HEAD > "$runtime/revision"
ok

stage=state_and_keys
umask 077
install -d -m 0755 "$pilot"
install -d -m 0755 "$pilot/public"
for dir in state keys max web; do
    install -d -o botmax-pilot-auth -g "$group" -m 0700 "$pilot/$dir"
done
install -d -o botmax-pilot-web -g "$group" -m 0700 "$cabinet" "$cabinet/data"
# The init command creates the witness, while systemd needs a writable bind for its parent.
install -d -o botmax-pilot-auth -g "$group" -m 0700 "$pilot/checkpoints"
as_auth() {
    runuser -u botmax-pilot-auth -- env -i PATH=/usr/bin:/bin LANG=C.UTF-8 \
        MAX_BOT_TOKEN=synthetic-test-token AWS_EC2_METADATA_DISABLED=true "$@"
}
as_auth /usr/bin/openssl genpkey -algorithm ED25519 -out "$pilot/keys/permit.pem"
as_auth /usr/bin/openssl pkey -in "$pilot/keys/permit.pem" -pubout > "$pilot/public/permit.pem"
chmod 0444 "$pilot/public/permit.pem"
as_auth "$python" -c 'import os,secrets,sys; fd=os.open(sys.argv[1],os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600); os.write(fd,("fixture-"+secrets.token_hex(32)).encode()); os.close(fd)' "$pilot/state/fixture-secret"
"$python" - "$pilot" <<'PY'
from pathlib import Path
import hashlib, json, pwd, sys
root = Path(sys.argv[1])
public = root / 'public/permit.pem'
def endpoint(role, socket):
    return {'path': '/run/botmax-pilot/' + socket, 'uid': pwd.getpwnam(f'botmax-pilot-{role}').pw_uid}
profile = {'public_key': str(public), 'public_pin': 'ed25519:' + hashlib.sha256(public.read_bytes()).hexdigest(),
           'controller_uid': pwd.getpwnam('botmax-pilot-auth').pw_uid, 'signer': endpoint('auth', 'authority/signer.sock')}
for role in ('max','web'):
    profile[role] = {'database': str(root / role / 'target.sqlite3'), 'socket': endpoint(role, f'{role}/writer.sock')}
(root / 'profile.json').write_text(json.dumps(profile, indent=2)+'\n')
PY
chmod 0444 "$pilot/profile.json"
( cd "$runtime/app"; as_auth "$python" -m payment_receipts.split init "$pilot/profile.json" \
    --root "$pilot/state/authority" --witness "$pilot/checkpoints/witness" --secret-file "$pilot/state/fixture-secret" )
for role in max web; do
    chown -R "botmax-pilot-$role:$group" "$pilot/$role"
    chmod 0700 "$pilot/$role"
    chmod 0600 "$pilot/$role/"target.sqlite3{,.mandatory}
    setfacl -m u:botmax-pilot-auth:--x "$pilot/$role"
    setfacl -m u:botmax-pilot-auth:r-- "$pilot/$role/target.sqlite3"
done
ok

stage=service_installation
for unit in "$ops"/units/*; do install -m 0644 "$unit" "/etc/systemd/system/${unit##*/}"; done
install -m 0644 "$ops/tmpfiles.conf" /etc/tmpfiles.d/botmax-pilot.conf
systemd-tmpfiles --create /etc/tmpfiles.d/botmax-pilot.conf
systemd-analyze verify --man=no /etc/systemd/system/botmax-pilot*.{service,socket,target}
systemctl daemon-reload
ok
printf 'Prepared at %s. Runtime stages are NOT_RUN.\n' "$(cat "$runtime/revision")"
