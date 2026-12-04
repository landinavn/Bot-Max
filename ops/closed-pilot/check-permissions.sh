#!/bin/sh
# Run as root on the separate Linux rehearsal host, after starting the roles.
set -eu
[ "$(id -u)" -eq 0 ] && [ "$#" -eq 2 ] || {
    printf '%s\n' 'Usage as root: check-permissions.sh ABSOLUTE_PYTHON PILOT_DIRECTORY' >&2
    exit 2
}
python=$1
pilot=$2
case "$pilot" in
    /*) ;;
    *) exit 2 ;;
esac
private="$pilot/keys/permit.pem"
public="$pilot/public/permit.pem"
for writer in max web; do
    other=max
    [ "$writer" = max ] && other=web
    subject="botmax-pilot-$writer"
    runuser -u "$subject" -- test -r "$public"
    runuser -u "$subject" -- test -w "$pilot/$writer/target.sqlite3"
    for hidden in "$private" "$pilot/state/authority/receipts.sqlite3" \
                  "$pilot/state/fixture-secret" "$pilot/$other/target.sqlite3"; do
        if runuser -u "$subject" -- test -r "$hidden"; then
            printf '%s\n' 'Writer has forbidden filesystem access' >&2
            exit 1
        fi
    done
    runuser -u "$subject" -- "$python" -c '
import socket
with socket.socket(socket.AF_UNIX) as client:
    client.settimeout(4)
    try:
        client.connect("/run/botmax-pilot/authority/signer.sock")
        client.sendall(b"{}\n")
        assert client.recv(256) == b"", "Signer accepted writer peer"
    except (PermissionError, BrokenPipeError, ConnectionResetError):
        pass
'
done
for writer in max web; do
    runuser -u botmax-pilot-auth -- test -r "$pilot/$writer/target.sqlite3"
    if runuser -u botmax-pilot-auth -- test -w "$pilot/$writer/target.sqlite3"; then
        printf '%s\n' 'Authority has forbidden write access to writer data' >&2
        exit 1
    fi
done
printf '%s\n' 'Writer file permissions and signer peer isolation verified'
