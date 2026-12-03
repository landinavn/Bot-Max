#!/usr/bin/env bash
set -euo pipefail
repo=/root/Bot-Max
pid=$(systemctl show botmax -p MainPID --value)
[[ "$pid" =~ ^[1-9][0-9]*$ ]]
args=(--db "$repo/database.sqlite3" --fsm "$BOTMAX_FSM_MEDIA_SNAPSHOT" --pid "$pid" --limit 1)
if [[ ${BOTMAX_MEDIA_PERMANENT_DELETE:-false} == true ]]; then
    args+=(--apply --approval /var/lib/botmax-media-lifecycle/activation.json)
fi
if [[ -d ${STUDIO_FILES_DIR:-$repo/studio_files} ]]; then
    args+=(--studio "${STUDIO_FILES_DIR:-$repo/studio_files}")
fi
"$repo/venv/bin/python" -m media_lifecycle_jobs "${args[@]}"
if [[ -n ${BOTMAX_MEDIA_SCRATCH:-} ]]; then
    scratch_args=()
    if [[ ${BOTMAX_MEDIA_PERMANENT_DELETE:-false} == true ]]; then
        scratch_args=(--apply)
    fi
    "$repo/venv/bin/python" -m media_scratch "${scratch_args[@]}"
fi
