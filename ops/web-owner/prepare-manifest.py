"""Hash the eight owner-approved Russian consent text files without changing them."""
import argparse
import hashlib
import json
from pathlib import Path
import re

KINDS = (
    'personal_data_processing', 'terms_acceptance', 'photo_processing', 'third_party_photo_authorization',
    'child_data_representative_confirmation', 'marketing_messages', 'analytics', 'portfolio_publication',
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('version', help='Approved revision if shared by all eight documents')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9._-]{1,48}', args.version):
        raise SystemExit('Use the exact approved revision identifier.')
    rows = []
    for kind in KINDS:
        path = args.directory / (kind + '.txt')
        if not path.is_file() or path.is_symlink() or path.stat().st_size > 256 * 1024:
            raise SystemExit('Missing or invalid exact text: ' + path.name)
        body = path.read_bytes()
        if not body.decode('utf-8').strip():
            raise SystemExit('Empty consent file: ' + path.name)
        rows.append({'kind': kind, 'version': args.version, 'language': 'ru', 'sha256': hashlib.sha256(body).hexdigest()})
    payload = (json.dumps(rows, indent=2) + '\n').encode()
    file = args.directory / 'manifest.json'
    with file.open('xb') as stream:
        file.chmod(0o600)
        stream.write(payload)
    print(hashlib.sha256(payload).hexdigest())


if __name__ == '__main__':
    main()
