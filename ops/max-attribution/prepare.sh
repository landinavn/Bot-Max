#!/usr/bin/env bash
# Prepare the native MAX update in a new local checkout. Do not start services.
set -euo pipefail
umask 077

fail() { printf '%s\n' "$1" >&2; exit 2; }
rehearsal=false
if [[ ${1:-} == --rehearsal ]]; then
    rehearsal=true
    shift
fi
[[ $# == 4 ]] || fail 'Usage: prepare.sh [--rehearsal] MAX_CHECKOUT EXACT_MAX_SHA REVIEWED_PR_SHA NEW_STAGING_DIR'
production=$(realpath -e -- "$1")
before=$2
reviewed=$3
stage=$4
repo=$(cd -- "$(dirname -- "$0")/../.." && pwd -P)
expected_tree=9966e0bd6469663f3ad40015d2a1668838585fef
reconstructed=5a10160e1344258d02296f7eac1b8742af65825e

[[ "$before" =~ ^[0-9a-f]{40}$ && "$reviewed" =~ ^[0-9a-f]{40}$ ]] || fail 'Pin complete Git SHAs.'
if $rehearsal; then
    [[ "$before" == "$reconstructed" ]] || fail 'Rehearsal requires the pinned reconstructed checkout.'
else
    [[ "$before" == cecfdad* ]] || fail 'MAX HEAD is outside the reviewed production snapshot.'
fi
[[ "$(git -C "$production" rev-parse HEAD)" == "$before" &&
   "$(git -C "$production" rev-parse 'HEAD^{tree}')" == "$expected_tree" ]] || fail 'MAX production tree differs from the checked tree.'
[[ "$(git -C "$repo" rev-parse HEAD)" == "$reviewed" ]] || fail 'Wrong attribution source revision.'
for tree in "$production" "$repo"; do
    [[ -z "$(git -C "$tree" status --porcelain --untracked-files=no)" ]] || fail 'Review tracked changes before preparing the update.'
done
[[ "$stage" == /* && "$stage" == "$(realpath -m -- "$stage")" && "$stage" != "$production/"* &&
   "$stage" != "$repo/"* && ! -e "$stage" && ! -L "$stage" ]] || fail 'Use a new absolute staging directory outside both checkouts.'

git -c core.hooksPath=/dev/null clone --quiet --shared --no-checkout -- "$production" "$stage"
git -C "$stage" -c core.hooksPath=/dev/null switch --quiet --detach "$before"
git -C "$repo" show "$reviewed:ops/max-attribution/production.patch" | git -C "$stage" apply --index --unidiff-zero -
mkdir -p -- "$stage/web/content"
for path in max_web_attribution.py web/content/max-attribution.json; do
    git -C "$repo" show "$reviewed:$path" > "$stage/$path"
    git -C "$stage" add -- "$path"
done
diff -u <(printf '%s\n' database.py handlers.py max_web_attribution.py web/content/max-attribution.json) \
    <(git -C "$stage" diff --cached --name-only) || fail 'The isolated change includes unexpected files.'
git -C "$stage" -c core.hooksPath=/dev/null -c user.name='Bot-Max release preparation' \
    -c user.email='release-preparation@example.invalid' commit --quiet -m 'Add isolated website attribution to production MAX'
[[ "$(git -C "$stage" rev-parse HEAD^)" == "$before" ]] || fail 'Unexpected prepared parent.'
printf 'rehearsal=%s\nparent=%s\nreviewed=%s\nprepared=%s\nprepared_tree=%s\n' \
    "$rehearsal" "$before" "$reviewed" "$(git -C "$stage" rev-parse HEAD)" "$(git -C "$stage" rev-parse 'HEAD^{tree}')"
