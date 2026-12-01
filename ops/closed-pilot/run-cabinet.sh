#!/bin/sh
set -eu

if [ "$#" -ne 3 ]; then
    printf '%s\n' 'Usage: run-cabinet.sh ABSOLUTE_PYTHON TEST_DATA_DIR WITNESS_DIR' >&2
    exit 2
fi
case "$1" in
    /*) ;;
    *) printf '%s\n' 'Supply an absolute path to the Python environment' >&2; exit 2 ;;
esac
repo=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$repo"
umask 077
exec env -i PATH=/usr/bin:/bin LANG=C.UTF-8 MAX_BOT_TOKEN=synthetic-test-token \
    PRIVATE_MEDIA_ENABLED=false PRIVATE_MEDIA_STORAGE_VERIFIED=false \
    "$1" -m web.fixtures.account_server --closed-pilot --upload --mock-provider \
    --directory "$2" --witness-directory "$3"
