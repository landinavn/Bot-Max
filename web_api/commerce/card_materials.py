"""Ordered source references for a postcard, with one permission scope per photo."""

from entitlements.repository import rows
from privacy.models import Permission
from privacy.requirements import Input
from web_api.security import APIError


SUBJECTS = {
    'own_adult': (Input.OWN_PHOTO, ()),
    'third_party': (Input.THIRD_PARTY_PHOTO, (Permission.THIRD_PARTY_PHOTO,)),
    'child': (Input.CHILD_PHOTO, (Permission.CHILD_REPRESENTATIVE,)),
    'group_adults': (Input.MULTIPLE_PEOPLE, (Permission.THIRD_PARTY_PHOTO,)),
    'group_children': (Input.MULTIPLE_PEOPLE, (Permission.THIRD_PARTY_PHOTO, Permission.CHILD_REPRESENTATIVE)),
}

ACTIVE = '''SELECT slot,position,kind,checksum,size FROM web_postcard_materials
    WHERE draft_id=? AND position IS NOT NULL ORDER BY position'''


async def load(db, row):
    if row.get('card_design'):
        row['card_materials'] = await rows(db, ACTIVE, (row['id'],))
    return row


def as_source(row, item):
    return {**row, 'material_id': item['slot'], 'subject': item['kind'],
            'photo_sha256': item['checksum'], 'photo_size': item['size']}


def source_rows(row):
    return [as_source(row, item) for item in row.get('card_materials', ())] or [row]


def select(row, slot):
    for source in source_rows(row):
        if source['subject'] and source['material_id'] == slot:
            return source
    raise APIError(409, 'photo_slot_changed')


def complete(row):
    return bool(row['wish'] or row.get('blank_caption')) and all(source['photo_sha256'] for source in source_rows(row))


def fingerprints(row):
    if row.get('card_design'):
        return tuple((source['material_id'], source['subject'], source['photo_sha256']) for source in source_rows(row))
    return ()
