"""Read-only comparison of a pinned candidate with the locally deployed MAX tree."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess


PRODUCTION_SNAPSHOT = {
    'commit': 'a8df27b1fdb9313efca5c2eddfb6bf200b5d4361',
    'tree': 'aad2646d219b48a840cc93b348e7fa613cc2fe48',
    'base': 'ea0110bfb1f2775404112673a69f23ba64bb30f8',
    'reviewed_integration': 'c39c949de1fa729389f6b9b15acccf446c89ad90',
    'reviewed_paths': {b'bot.py', b'handlers.py', b'media_lifecycle_web.py', b'postcard_builder.py'},
}
PRODUCTION_AUDIO_UPDATE = {
    'commit': 'cecfdad',
    'tree': '9966e0bd6469663f3ad40015d2a1668838585fef',
    'base': PRODUCTION_SNAPSHOT['base'],
    'reviewed_integration': '13c578c9c0328a39dc29b92693b85ac9eaa5cd37',
    'reviewed_paths': {b'bot.py', b'handlers.py', b'media_lifecycle_web.py', b'postcard_builder.py',
                       b'ded_moroz_broadcast.py', b'ded_moroz_sales.py'},
}


class Refused(ValueError):
    pass


def git(repo, *args, extra=None):
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    if extra is not None:
        env['GIT_ALTERNATE_OBJECT_DIRECTORIES'] = str(extra)
    result = subprocess.run(['git', '-C', str(repo), *args], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, check=False, timeout=30)
    if result.returncode:
        raise Refused('git_comparison_unavailable')
    return result.stdout


def changes(repo, left, right, extra):
    return set(git(repo, 'diff', '--name-only', '--no-renames', '-z', left, right, '--', extra=extra).split(b'\0')) - {b''}


def reviewed_production_tree(candidate, max_sha, candidate_sha, alternates, deployed, differ):
    snapshot = next((known for known in (PRODUCTION_SNAPSHOT, PRODUCTION_AUDIO_UPDATE)
                     if max_sha.startswith(known['commit'])), None)
    if snapshot is None:
        return False
    max_tree_hash = git(candidate, 'rev-parse', f'{max_sha}^{{tree}}', extra=alternates).decode().strip()
    if max_tree_hash != snapshot['tree']:
        return False
    reviewed = snapshot['reviewed_integration']
    if git(candidate, 'merge-base', reviewed, candidate_sha, extra=alternates).decode().strip() != reviewed:
        return False
    expected_paths = changes(candidate, snapshot['base'], max_sha, alternates)
    reviewed_paths = changes(candidate, max_sha, reviewed, alternates) & expected_paths
    drift = changes(candidate, reviewed, candidate_sha, alternates)
    return (deployed == expected_paths and differ & deployed == reviewed_paths == snapshot['reviewed_paths']
            and not drift & deployed)


def compare(candidate, max_tree, candidate_sha, max_sha):
    for sha in (candidate_sha, max_sha):
        if not re.fullmatch(r'[0-9a-f]{40}', sha):
            raise Refused('exact_shas_required')
    if git(candidate, 'rev-parse', 'HEAD').decode().strip() != candidate_sha:
        raise Refused('unexpected_candidate_head')
    if git(max_tree, 'rev-parse', 'HEAD').decode().strip() != max_sha:
        raise Refused('unexpected_max_head')
    if git(candidate, 'status', '--porcelain', '--untracked-files=no') or git(
            max_tree, 'status', '--porcelain', '--untracked-files=no'):
        raise Refused('tracked_changes_present')
    alternates = Path(git(max_tree, 'rev-parse', '--path-format=absolute', '--git-path', 'objects').decode().strip())
    base = git(candidate, 'merge-base', candidate_sha, max_sha, extra=alternates).decode().strip()
    deployed = changes(candidate, base, max_sha, alternates)
    proposed = changes(candidate, base, candidate_sha, alternates)
    differ = changes(candidate, max_sha, candidate_sha, alternates)
    return dict(base=base, exact_production_ancestor=base == max_sha,
                reviewed_production_tree=reviewed_production_tree(candidate, max_sha, candidate_sha, alternates, deployed, differ),
                changed_on_max=len(deployed),
                changed_on_candidate=len(proposed), max_paths_differ=len(deployed & differ),
                both_edited_and_different=len(deployed & proposed & differ))


def main():
    parser = argparse.ArgumentParser(description='Read-only release preflight')
    parser.add_argument('--candidate', type=Path, required=True)
    parser.add_argument('--max-tree', type=Path, required=True)
    parser.add_argument('--candidate-sha', required=True)
    parser.add_argument('--max-sha', required=True)
    parser.add_argument('--disk-at', type=Path, required=True)
    parser.add_argument('--minimum-free-mib', type=int, default=2048)
    args = parser.parse_args()
    try:
        if args.minimum_free_mib < 1024:
            raise Refused('invalid_free_space_budget')
        result = compare(args.candidate, args.max_tree, args.candidate_sha, args.max_sha)
        result['free_mib'] = shutil.disk_usage(args.disk_at).free // (1024**2)
        result['disk_budget_met'] = result['free_mib'] >= args.minimum_free_mib
        verified = result['exact_production_ancestor'] or result['reviewed_production_tree']
        result['status'] = 'checked' if result['disk_budget_met'] and verified else 'hold'
    except (OSError, Refused, subprocess.TimeoutExpired) as error:
        print(json.dumps({'status': 'refused', 'reason': str(error) if isinstance(error, Refused) else 'local_check_failed'}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result['status'] == 'checked' else 1


if __name__ == '__main__':
    raise SystemExit(main())
