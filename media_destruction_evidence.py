"""Prepare private draft acts from verified outcomes in the lifecycle journal."""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3

from media_legacy_plan import _protected, _read, _write
from media_lifecycle_runtime import ManagedLedger, STATE, _lock, digest
from media_retention import RetentionError

CATEGORIES = {'image': 'изображения', 'audio': 'аудиозаписи', 'video': 'видеозаписи', 'text': 'текст задания'}
REASONS = {'retention': 'окончание срока хранения', 'request': 'удовлетворённое обращение субъекта',
           'purpose_completed': 'достижение цели обработки', 'reviewed': 'решение по результатам проверки'}


def _short(value):
    return (isinstance(value, str) and 0 < len(value) <= 300 and value.strip() == value
            and all(c.isprintable() for c in value) and '://' not in value)


def _party(value, fields):
    return isinstance(value, dict) and set(value) == fields and all(_short(v) for v in value.values())


def draft(ledger, manifest):
    required = {'operator', 'processors', 'performers', 'entries', 'subject_mapping_reviewed'}
    if not isinstance(manifest, dict) or set(manifest) != required or manifest['subject_mapping_reviewed'] is not True:
        raise RetentionError('A reviewed private destruction manifest is required')
    party = {'name', 'address'}
    performer = {'name', 'role'}
    if (not _party(manifest['operator'], party) or not isinstance(manifest['processors'], list)
            or not all(_party(p, party) for p in manifest['processors']) or not isinstance(manifest['performers'], list)
            or not manifest['performers'] or not all(_party(p, performer) for p in manifest['performers'])
            or not isinstance(manifest['entries'], list) or not 1 <= len(manifest['entries']) <= 100):
        raise RetentionError('Incomplete operator, performer or scope information')
    seen, journal = set(), []
    with ledger._connection() as db:
        for entry in manifest['entries']:
            if (not isinstance(entry, dict) or set(entry) != {'event', 'owner', 'subject', 'category', 'system', 'reason'}
                    or type(entry['event']) is not int or entry['event'] <= 0 or entry['event'] in seen
                    or not _short(entry['owner']) or not _short(entry['subject']) or not _short(entry['system'])
                    or entry['category'] not in CATEGORIES or entry['reason'] not in REASONS):
                raise RetentionError('Invalid event, category or verified subject mapping')
            row = db.execute('''SELECT e.observed,o.owner,o.state,p.store,p.method FROM managed_events e
                JOIN managed_objects o ON o.ref=e.ref JOIN managed_deletion_evidence p ON p.event=e.seq
                WHERE e.seq=? AND e.action='deleted' ''', (entry['event'],)).fetchone()
            if (not row or row['state'] != 'deleted' or row['owner'] != digest(entry['owner'])
                    or row['method'] != 'deleted_and_verified'):
                raise RetentionError('The event does not prove destruction for this owner')
            seen.add(entry['event'])
            date = datetime.fromtimestamp(row['observed'], timezone.utc).isoformat()
            journal.append({'operation': entry['event'], 'subject': entry['subject'],
                            'category': CATEGORIES[entry['category']], 'system': entry['system'],
                            'reason': REASONS[entry['reason']], 'date_utc': date,
                            'method': 'условное удаление и повторная проверка' if row['store'].startswith('s3:')
                            else 'удаление проверенного локального файла', 'confirmation': 'deleted_and_verified'})
    return {'act': {'status': 'draft_requires_signature', 'operator': manifest['operator'],
                    'processors': manifest['processors'], 'performers': manifest['performers'],
                    'entries': journal, 'signatures': []}, 'journal_extract': journal}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    try:
        ledger = ManagedLedger(os.environ[STATE])
        with _lock(exclusive=True):
            ledger.verify_checkpoint()
            _protected(args.output)
            report = draft(ledger, _read(args.manifest))
            _write(args.output, report)
        print(json.dumps({'status': 'draft_created', 'records': len(report['journal_extract'])}))
        return 0
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        print(json.dumps({'status': 'blocked'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
