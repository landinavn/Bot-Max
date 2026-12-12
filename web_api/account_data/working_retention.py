"""Resolve working Web material ownership through existing retention records."""

from contextlib import closing
import sqlite3
from uuid import UUID

from media_lifecycle_runtime import configured, require_readable
from private_media import PREFIX, MediaError
from privacy.models import Actor, Channel
from web_api.commerce.upload_storage import thread_call

OWNED = """
    SELECT w.asset_id AS asset FROM account_data_works w WHERE w.public_id=? AND w.account_id=?
    UNION ALL SELECT m.slot FROM web_postcard_materials m JOIN web_postcards p ON p.id=m.draft_id
        WHERE m.slot=? AND p.owner=?
"""
FULFILLMENT_OWNED = """
    UNION ALL SELECT NULL FROM web_fulfillment_orders WHERE id=? AND owner=?
    UNION ALL SELECT i.asset FROM web_fulfillment_inputs i JOIN web_fulfillment_orders f ON f.id=i.order_id
        WHERE i.asset=? AND f.owner=?
"""


class WorkingMediaAccess:
    def __init__(self, database, *, fulfillment=True):
        if not database.is_absolute() or not configured():
            raise ValueError('The existing working media lifecycle must be configured')
        self.database = database
        self.fulfillment = fulfillment

    async def processing_allowed(self, actor, material):
        return await thread_call(self.processing_allowed_in_executor, actor, material)

    def processing_allowed_in_executor(self, actor, material):
        if type(actor) is not Actor or actor.channel is not Channel.WEB or not configured():
            return False
        try:
            reference = UUID(material)
            owner = actor.subject.identifier
            with closing(sqlite3.connect(self.database.as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                args = (material, owner, material, owner)
                query = OWNED
                if self.fulfillment:
                    args += (material, owner, reference.hex, owner)
                    query += FULFILLMENT_OWNED
                found = db.execute(query, args).fetchone()
            if found is None:
                return False
            if found[0] is not None:
                require_readable(PREFIX + UUID(found[0]).hex)
            return True
        except (OSError, sqlite3.Error, MediaError, ValueError, TypeError):
            return False
