#!/usr/bin/env bash
set -euo pipefail
repo=/root/Bot-Max
pid=$(systemctl show botmax -p MainPID --value)
[[ "$pid" =~ ^[1-9][0-9]*$ ]]
state=/var/lib/botmax-media-lifecycle
args=(--db "$repo/database.sqlite3" --fsm "$BOTMAX_FSM_MEDIA_SNAPSHOT" --pid "$pid"
    --limit "${BOTMAX_MEDIA_BATCH_SIZE:-5}" --time-budget "${BOTMAX_MEDIA_TIME_BUDGET:-30}" --pause-file "$state/pause")
if [[ -n ${BOTMAX_WEB_MEDIA_DB:-} || -n ${BOTMAX_WEB_MEDIA_REGISTRY:-} ]]; then
    args+=(--web-db "${BOTMAX_WEB_MEDIA_DB:?missing Web business database}" --web-media-registry "${BOTMAX_WEB_MEDIA_REGISTRY:?missing Web media registry}")
fi
if [[ -n ${BOTMAX_WEB_MEDIA_FILES:-} ]]; then
    args+=(--web-files "$BOTMAX_WEB_MEDIA_FILES")
fi
if [[ -n ${BOTMAX_WEB_MEDIA_INPUTS:-} ]]; then
    args+=(--web-files "$BOTMAX_WEB_MEDIA_INPUTS")
fi
if [[ ${BOTMAX_MEDIA_PERMANENT_DELETE:-false} == true ]]; then
    args+=(--apply --approval "$state/activation.json")
fi
if [[ -d ${STUDIO_FILES_DIR:-$repo/studio_files} ]]; then
    args+=(--studio "${STUDIO_FILES_DIR:-$repo/studio_files}")
fi
"$repo/venv/bin/python" -m media_lifecycle_jobs "${args[@]}"
if [[ -n ${BOTMAX_MEDIA_SCRATCH:-} ]]; then
    scratch_args=()
    if [[ ${BOTMAX_MEDIA_PERMANENT_DELETE:-false} == true && ! -e $state/pause && ! -L $state/pause ]]; then
        scratch_args=(--apply)
    fi
    "$repo/venv/bin/python" -m media_scratch "${scratch_args[@]}"
fi
