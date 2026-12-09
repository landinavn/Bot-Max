#!/usr/bin/env bash
# Build a reviewable MAX-only update in an isolated checkout. No services are invoked.
set -euo pipefail
umask 077
if [[ $# != 4 ]]; then
    printf '%s\n' 'Usage: prepare-max-update.sh PRODUCTION_CHECKOUT EXACT_PRODUCTION_SHA EXACT_REVIEWED_PR_SHA NEW_STAGING_DIR' >&2
    exit 2
fi
production=$(realpath -e -- "$1")
expected=$2
reviewed=$3
stage=$4
source_repo=$(cd -- "$(dirname -- "$0")/../.." && pwd -P)
previous_policy=0d7c62dac2177f73b6041aa3fd35c84755455531
installed_lifecycle=ea0110bfb1f2775404112673a69f23ba64bb30f8
fail() { printf '%s\n' "$1" >&2; exit 2; }
[[ "$expected" =~ ^[0-9a-f]{40}$ && "$reviewed" =~ ^[0-9a-f]{40}$ ]] || fail 'Full commit SHAs required.'
[[ "$stage" == /* && ! -e "$stage" && ! -L "$stage" ]] || fail 'Use a new absolute staging directory.'
[[ "$(git -C "$source_repo" rev-parse HEAD)" == "$reviewed" ]] || fail 'Wrong reviewed source checkout.'
[[ -z "$(git -C "$source_repo" status --porcelain --untracked-files=no)" ]] || fail 'Reviewed source has tracked edits.'
if git -C "$source_repo" cat-file -e "$reviewed:max_web_attribution.py"; then
    fail 'The reviewed MAX handlers require the website attribution schema and catalogue. Use the reviewed media-only source checkout.'
fi
git -C "$source_repo" merge-base --is-ancestor "$previous_policy" "$reviewed"
[[ "$(git -C "$production" rev-parse HEAD)" == "$expected" ]] || fail 'Production HEAD changed.'
[[ -z "$(git -C "$production" status --porcelain --untracked-files=no)" ]] || fail 'Tracked production changes need review.'
git -C "$production" merge-base --is-ancestor "$installed_lifecycle" "$expected" || fail 'Installed history does not prove PR 312 ancestry.'
paths=(bot.py handlers.py postcard_builder.py media_archive_snapshot.py media_cleanup_alerts.py media_dependency_inventory.py
       media_destruction_evidence.py media_legacy_executor.py media_legacy_plan.py media_lifecycle_graph.py
       media_lifecycle_manual.py media_lifecycle_runtime.py media_retention.py
       media_retention_policy.py media_retention_storage.py media_safe_backup.py
       ops/media-lifecycle/botmax-media-scratch.service ops/media-lifecycle/run-lifecycle.sh)
patch=$(mktemp /tmp/botmax-max-only.XXXXXX)
trap 'rm -f -- "$patch"' EXIT
# Paths in the allowlist exclude Web, payment infrastructure, configuration and databases.
git -C "$source_repo" diff --binary --full-index "$previous_policy" "$reviewed" -- "${paths[@]}" > "$patch"
# The scheduler also contains the optional Web dependency reader. Its protocol
# came after PR 312. Without Web paths configured it only checks MAX.
git -C "$source_repo" diff --binary --full-index "$installed_lifecycle" "$reviewed" -- \
    media_lifecycle_jobs.py media_lifecycle_web.py >> "$patch"
[[ -s "$patch" ]] || fail 'The reviewed MAX patch is empty.'
git -c core.hooksPath=/dev/null clone --quiet --no-hardlinks --no-checkout -- "$production" "$stage"
git -C "$stage" -c core.hooksPath=/dev/null checkout --quiet --detach "$expected"
# Use base blobs from the reviewed checkout, including retention files introduced by PR 312.
git -C "$stage" fetch --quiet --no-tags "$source_repo" "$reviewed"
git -C "$stage" -c core.hooksPath=/dev/null apply --index --3way "$patch"
git -C "$stage" diff --cached --check
git -C "$stage" -c core.hooksPath=/dev/null -c user.name='Bot-Max release preparation' \
    -c user.email='release-preparation@example.invalid' commit --quiet -m 'Update MAX media lifecycle from reviewed PR 313'
[[ "$(git -C "$stage" rev-parse HEAD^)" == "$expected" ]] || fail 'Unexpected prepared parent.'
printf 'reviewed=%s\nparent=%s\nprepared=%s\n' "$reviewed" "$expected" "$(git -C "$stage" rev-parse HEAD)"
