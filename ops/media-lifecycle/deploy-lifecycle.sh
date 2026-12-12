#!/usr/bin/env bash
# Invoke from a checkout of the reviewed candidate with its full commit SHA.
set -euo pipefail
umask 077
repo=/root/Bot-Max
state=/var/lib/botmax-media-lifecycle
backup_dir=/var/backups/botmax-media-lifecycle
env_dir=/etc/botmax
environment=$env_dir/media-lifecycle.env
dropin=/etc/systemd/system/botmax.service.d/70-media-lifecycle.conf
original=47363d12e0cf9843114310c5d7521c4a00b6440f
production_tree=7d0bf6e2423a9d95e024959b0d97732b8531ce82
candidate_dir=$(cd "$(dirname "$0")/../.." && pwd -P)
mode=${1:-check}
release=${2:-}
back_to=${3:-}
py=$repo/venv/bin/python
branch=release/media-lifecycle-production

fail() { printf '%s\n' "$1" >&2; exit 2; }
check_git() {
    [[ "$release" =~ ^[a-f0-9]{40}$ ]] || fail 'Full reviewed candidate SHA required.'
    [[ $(git -C "$candidate_dir" rev-parse HEAD) == "$release" ]] || fail 'Wrong candidate checkout.'
    [[ -z $(git -C "$candidate_dir" status --porcelain --untracked-files=no) ]] || fail 'Candidate checkout has tracked edits.'
    [[ $(git -C "$repo" rev-parse HEAD) == "$original" ]] || fail 'Production revision differs. Stop and compare.'
    [[ $(git -C "$repo" rev-parse 'HEAD^{tree}') == "$production_tree" ]] || fail 'Production tree differs.'
    [[ -z $(git -C "$repo" status --porcelain --untracked-files=no) ]] || fail 'Production checkout has tracked edits.'
}
check_service() {
    systemctl is-active --quiet botmax || fail 'botmax is inactive.'
    [[ $(systemctl show botmax -p WorkingDirectory --value) == "$repo" ]] || fail 'Unexpected app path.'
    local account
    account=$(systemctl show botmax -p User --value)
    [[ -z "$account" || "$account" == root ]] || fail 'Adapt unit ownership to the production service UID.'
    [[ -x "$py" ]] || fail 'Existing Python environment is missing.'
    "$py" -c 'from importlib.metadata import version; assert version("aiohttp") == "3.14.5"' || fail 'Unexpected aiohttp version.'
}
verify_db() {
    "$py" - "$repo/database.sqlite3" <<'PY'
from pathlib import Path
import sqlite3
import sys
with sqlite3.connect(Path(sys.argv[1]).as_uri()+'?mode=ro', uri=True, timeout=5) as db:
    if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
        raise SystemExit(2)
PY
}
verify_live() {
    systemctl is-active --quiet botmax &&
        (cd "$repo"; "$py" -m media_dependency_inventory --request-fsm "$state/fsm.json.sock") &&
        systemctl start botmax-media-lifecycle.service
}

case "$mode" in
check|install)
    check_service
    check_git
    verify_db
    available=$(df -PB1 "$repo" | awk 'NR==2 {print $4}')
    (( available >= 1073741824 )) || fail 'Insufficient free space at checkout.'
    printf '%s\n' 'PASS: production tree, live service, database, aiohttp and workspace.'
    [[ "$mode" == install ]] || exit 0
    [[ $EUID -eq 0 ]] || fail 'Root required for the authorized installation.'
    [[ "$back_to" =~ ^[[:xdigit:]]{40,64}$ ]] || fail 'Existing backup encryption key fingerprint required.'
    command -v gpg >/dev/null
    gpg --batch --list-keys "$back_to" >/dev/null 2>&1 || fail 'Backup encryption key is unavailable.'
    [[ ! -e "$environment" && ! -e "$dropin" ]] || fail 'Installation already exists. Review it before changing it.'
    [[ ! -e "$state/retention.sqlite" ]] || fail 'An existing ledger must be reviewed and preserved.'
    git -C "$repo" fetch --no-tags "$candidate_dir" "$release"
    git -C "$repo" show-ref --verify --quiet "refs/heads/$branch" && fail 'The local release branch already exists.'
    tree=$(git -C "$repo" merge-tree --write-tree HEAD "$release")
    [[ "$tree" == "$(git -C "$repo" rev-parse "$release^{tree}")" ]] || fail 'Unexpected combined release tree.'
    install -d -m 0700 "$state" "$backup_dir" "$state/scratch"
    install -d -m 0755 "$env_dir" "$(dirname "$dropin")"
    export BOTMAX_MEDIA_RETENTION_LEDGER="$state/retention.sqlite"
    (cd "$candidate_dir"; "$py" -m media_retention init --ledger "$BOTMAX_MEDIA_RETENTION_LEDGER";
       "$py" -c 'from media_lifecycle_runtime import ManagedLedger, STATE, ensure_configured; import os; ensure_configured(); ManagedLedger(os.environ[STATE]).publish_checkpoint(initialize=True)')
    archive=$(mktemp "$backup_dir/pre-upgrade.XXXXXX.gpg")
    trap 'rm -f -- "$archive"' EXIT
    backup_args=(--db "$repo/database.sqlite3" --retention-ledger "$BOTMAX_MEDIA_RETENTION_LEDGER")
    registry=${BOTMAX_BACKUP_PRIVATE_REGISTRY:-$repo/private_media.sqlite3}
    studio=${BOTMAX_BACKUP_STUDIO:-$repo/studio_files}
    [[ ! -f "$registry" ]] || backup_args+=(--private-registry "$registry")
    [[ ! -d "$studio" ]] || backup_args+=(--studio "$studio")
    (cd "$candidate_dir"; "$py" -m media_safe_backup "${backup_args[@]}") |
        gpg --batch --yes --recipient "$back_to" --encrypt --output "$archive"
    [[ -s "$archive" ]] || fail 'Empty encrypted backup.'
    sha256sum "$archive" > "$archive.sha256"
    sha256sum --status --check "$archive.sha256"
    trap - EXIT
    git -C "$repo" switch -c "$branch"
    git -C "$repo" merge --no-ff --no-edit "$release"
    cat > "$environment" <<CONF
BOTMAX_MEDIA_PERMANENT_DELETE=false
BOTMAX_MEDIA_RETENTION_LEDGER=$state/retention.sqlite
BOTMAX_FSM_MEDIA_SNAPSHOT=$state/fsm.json
BOTMAX_MEDIA_SCRATCH=$state/scratch
CONF
    cat > "$dropin" <<CONF
[Service]
EnvironmentFile=$environment
CONF
    if [[ -d "$studio" && "$studio" != "$repo/studio_files" ]]; then
        printf 'STUDIO_FILES_DIR=%s\n' "$studio" >> "$environment"
    fi
    install -m 0644 "$repo/ops/media-lifecycle/botmax-media-lifecycle."{timer,service} /etc/systemd/system/
    systemctl daemon-reload
    systemctl restart botmax || true
    for attempt in 1 2 3 4 5; do
        if verify_live; then
            systemctl enable --now botmax-media-lifecycle.timer
            printf '%s\n' 'PASS: observation-only release is operating.'
            exit 0
        fi
        sleep 2
    done
    printf '%s\n' 'Health check failed. Rolling back observation-only release.' >&2
    "$0" rollback
    exit 2
    ;;
freeze)
    [[ -f "$environment" ]] || fail 'Lifecycle environment is missing.'
    sed -i 's/^BOTMAX_MEDIA_PERMANENT_DELETE=.*/BOTMAX_MEDIA_PERMANENT_DELETE=false/' "$environment"
    systemctl disable --now botmax-media-lifecycle.timer
    systemctl stop botmax-media-lifecycle.service
    printf '%s\n' 'Cleanup is frozen. The compatible reader stays active.'
    ;;
rollback)
    [[ $(git -C "$repo" branch --show-current) == "$branch" ]] || fail 'Unexpected release branch.'
    "$0" freeze
    "$py" - "$state/retention.sqlite" <<'PY'
from pathlib import Path
import sqlite3
import sys
with sqlite3.connect(Path(sys.argv[1]).as_uri()+'?mode=ro', uri=True) as db:
    if db.execute("SELECT 1 FROM managed_objects WHERE state!='retained' LIMIT 1").fetchone():
        raise SystemExit('Deletion has been attempted. Keep the compatible release and authoritative ledger.')
PY
    [[ $(git -C "$repo" rev-parse update/ded-moroz-prices-20261202) == "$original" ]] || fail 'Rollback revision differs. Verify before restarting.'
    git -C "$repo" switch update/ded-moroz-prices-20261202
    mv "$dropin" "$state/dropin-disabled.conf"
    systemctl daemon-reload
    systemctl restart botmax
    systemctl is-active --quiet botmax
    ;;
*) fail 'Usage: deploy-lifecycle.sh check|install|freeze|rollback [REVIEWED_SHA] [BACKUP_KEY_FINGERPRINT]' ;;
esac
