#!/usr/bin/env bash
set -euo pipefail
[[ ${BOTMAX_MEDIA_PERMANENT_DELETE:-false} == false ]]
repo=/opt/botmax-linked-20261210
state=/var/lib/botmax-media-lifecycle
pid=$(systemctl show botmax.service -p MainPID --value)
[[ "$pid" =~ ^[1-9][0-9]*$ ]]
args=(--db "$BOTMAX_DATABASE_PATH" --fsm "$BOTMAX_FSM_MEDIA_SNAPSHOT" --pid "$pid"
      --limit "${BOTMAX_MEDIA_BATCH_SIZE:-5}" --time-budget "${BOTMAX_MEDIA_TIME_BUDGET:-30}" --pause-file "$state/pause")
if [[ -n ${BOTMAX_WEB_MEDIA_DB:-} || -n ${BOTMAX_WEB_MEDIA_REGISTRY:-} ]]; then
    args+=(--web-db "${BOTMAX_WEB_MEDIA_DB:?}" --web-media-registry "${BOTMAX_WEB_MEDIA_REGISTRY:?}")
fi
for path in "${BOTMAX_WEB_MEDIA_FILES:-}" "${BOTMAX_WEB_MEDIA_INPUTS:-}"; do
    if [[ -n $path ]]; then args+=(--web-files "$path"); fi
done
if [[ -d "$STUDIO_FILES_DIR" ]]; then args+=(--studio "$STUDIO_FILES_DIR"); fi
"$repo/venv/bin/python" -B -m media_lifecycle_jobs "${args[@]}"
if [[ -n ${BOTMAX_MEDIA_SCRATCH:-} ]]; then "$repo/venv/bin/python" -B -m media_scratch; fi
