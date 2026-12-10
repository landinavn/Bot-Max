"""Record cases for which invoice-level allocation is not yet supported by evidence."""
import re

from accounts.storage import connect, transaction
from entitlements.errors import Conflict, InvalidOperation, NotFound
from entitlements.models import token
from entitlements.repository import one


async def decide(authority, case, order_num, outcome, evidence):
    token(case)
    token(order_num)
    if outcome not in ('reviewed_pending_evidence', 'resolved_without_rights_change'):
        raise InvalidOperation('This route records evidence, not a balance adjustment')
    if not isinstance(evidence, str) or not re.fullmatch(r'[0-9a-f]{64}', evidence):
        raise InvalidOperation('A verified evidence digest is required')
    async with connect(authority.path, 10) as db, transaction(db):
        purchase = await one(db, "SELECT id,member FROM image_purchases WHERE channel='max' AND order_num=?",
                             (order_num,))
        if purchase is None:
            raise NotFound('Historical purchase missing')
        await authority._change(db, purchase['member'], outcome, purchase['id'], evidence,
                                'historical-review:' + case + ':' + outcome)
    return {'state': outcome}
