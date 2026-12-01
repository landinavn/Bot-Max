#!/bin/bash
set -Eeuo pipefail

[[ $# == 1 && $1 == --isolated-host ]] || {
    printf '%s\n' 'Usage as root on the isolated VM: rehearse.sh --isolated-host' >&2
    exit 2
}
root=/opt/botmax-pilot
pilot=/srv/botmax-pilot
py="$root/venv/bin/python"
verify="$root/app/ops/closed-pilot/deploy/verify.py"
namespace=botmax-pilot
target=botmax-pilot.target
steps=(preflight service_start network_isolation file_permissions cabinet invalid_signature signer_failure max_writer_failure controller_recovery web_writer_failure repeat_and_balances)
declare -A completed
stage=preflight
started=0
finish() {
    local rc=$? item
    if (( rc )); then
        printf 'FAIL %s\n' "$stage" >&2
        if (( started )); then systemctl stop "$target" || printf 'FAIL automatic_stop\n' >&2; fi
    fi
    for item in "${steps[@]}"; do
        if [[ $item != "$stage" && ! ${completed[$item]+yes} ]]; then printf 'NOT_RUN %s\n' "$item"; fi
    done
    exit "$rc"
}
trap finish EXIT
step() {
    stage=$1
    shift
    "$@"
    printf 'PASS %s\n' "$stage"
    completed[$stage]=1
    stage=
}

local_net() { ip netns exec "$namespace" "$@"; }
auth() {
    runuser -u botmax-pilot-auth -- env -i PATH=/usr/bin:/bin LANG=C.UTF-8 "$@"
}
payment_request() { local_net runuser -u botmax-pilot-auth -- env -i PATH=/usr/bin:/bin "$py" "$verify" "$@"; }
inspect() { "$py" "$verify" state "$@"; }
ready_hook() {
    local n
    for n in {1..30}; do
        if [[ $(local_net curl --noproxy '*' -s -o /dev/null -w '%{http_code}' --max-time 1 http://127.0.0.1:4287/prodamus/webhook) == 405 ]]; then return 0; fi
        sleep 1
    done
    return 1
}
preflight() {
    [[ $EUID == 0 && $(cat /proc/1/comm) == systemd ]] || {
        printf '%s\n' 'Root and a booted systemd host are required' >&2
        return 2
    }
    case "$(hostname -s)" in landinavn|landinavn-*) return 2;; esac
    [[ ! -e /root/Bot-Max ]] || return 2
    if systemctl is-active --quiet botmax.service; then
        printf '%s\n' 'An active Bot-Max service was found' >&2
        return 2
    fi
    exec 9>/run/lock/botmax-pilot-rehearsal.lock
    flock -n 9
    [[ -f $root/revision && -f $pilot/profile.json && -f $pilot/checkpoints/witness/fixture.pin ]]
    if systemctl is-active --quiet "$target"; then
        printf '%s\n' 'Stop the previous rehearsal first' >&2
        return 1
    fi
    [[ ! -e /run/netns/botmax-pilot ]]
    inspect missing missing
    printf 'Revision %s\n' "$(cat "$root/revision")"
}
start() {
    started=1
    systemctl start "$target"
    auth "$py" "$verify" wait-peers "$pilot/profile.json"
    ready_hook
    curl --noproxy '*' -fsS --retry 15 --retry-all-errors --retry-delay 1 --max-time 3 \
        http://127.0.0.1:4173/api/v1/health/ready >/dev/null
}
network_isolation() {
    local service pid current expected outside inside
    expected=$(stat -Lc '%i' "/run/netns/$namespace")
    [[ $(stat -Lc '%i' /proc/self/ns/net) != "$expected" ]]
    for service in signer controller max web cabinet ui proxy; do
        pid=$(systemctl show -p MainPID --value "botmax-pilot-$service.service")
        [[ $pid =~ ^[1-9][0-9]*$ ]]
        current=$(stat -Lc '%i' "/proc/$pid/ns/net")
        [[ $current == "$expected" ]]
    done
    [[ -z $(ip -n "$namespace" -4 route show default) && -z $(ip -n "$namespace" -6 route show default) ]]
    local_net "$py" "$verify" egress
    outside=$(ss -H -ltn '( sport = :4173 or sport = :4186 or sport = :4187 or sport = :4287 )' | awk '{print $4}' | sort)
    inside=$(local_net ss -H -ltn | awk '{print $4}' | sort)
    [[ $outside == '127.0.0.1:4173' && $inside == $'127.0.0.1:4173\n127.0.0.1:4186\n127.0.0.1:4287' ]]
}
cabinet_check() { "$py" "$verify" cabinet; }
bad_signature() {
    payment_request bad-signature
    inspect missing missing
}
signer_failure() {
    systemctl stop botmax-pilot-signer.service
    payment_request deliver max 503
    inspect settlement_pending missing
    systemctl start botmax-pilot-signer.service
    auth "$py" "$verify" wait-peers "$pilot/profile.json"
}
max_failure() {
    systemctl stop botmax-pilot-max.service
    payment_request deliver max 503
    inspect settlement_pending missing
    systemctl start botmax-pilot-max.service
    auth "$py" "$verify" wait-peers "$pilot/profile.json"
}
recover_controller() {
    systemctl restart botmax-pilot-controller.service
    ready_hook
    # Recovery on startup, with no redelivery.
    inspect settled missing
}
web_failure() {
    systemctl stop botmax-pilot-web.service
    payment_request deliver web 503
    inspect settled settlement_pending
    systemctl start botmax-pilot-web.service
    auth "$py" "$verify" wait-peers "$pilot/profile.json"
    payment_request deliver web 200
    inspect settled settled
}
replay() {
    for _ in 1 2; do
        payment_request deliver max 200
        payment_request deliver web 200
    done
    inspect settled settled
}
step preflight preflight
step service_start start
step network_isolation network_isolation
step file_permissions /bin/sh "$root/app/ops/closed-pilot/check-permissions.sh" "$py" "$pilot"
step cabinet cabinet_check
step invalid_signature bad_signature
step signer_failure signer_failure
step max_writer_failure max_failure
step controller_recovery recover_controller
step web_writer_failure web_failure
step repeat_and_balances replay
printf '%s\n' 'Pilot is running. Stop botmax-pilot-proxy.socket, then botmax-pilot.target.'
