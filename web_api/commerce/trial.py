"""One explicit TEST claim. A verified MAX association requires separate policy."""

from entitlements.models import GrantSpec, VerifiedGrantEvent
from entitlements.repository import one
from web_api.security import APIError
from .catalog import PRODUCTS


async def claim_trial(store, ledger, owner):
    async with store.write() as db:
        claimed = await one(db, 'SELECT verified FROM web_trial_claims WHERE owner=?', (owner,))
        if claimed is None:
            linked = await one(db, """SELECT 1 FROM account_identities
                WHERE account_id=? AND provider='max' AND verified_at IS NOT NULL""", (owner,))
            prior = await one(db, """SELECT 1 FROM entitlement_grants
                WHERE account_id=? AND kind='image_credit' AND bucket='trial'""", (owner,))
            if linked or prior:
                raise APIError(409, 'trial_unavailable')
            claimed = {'verified': store.now()}
            await db.execute('INSERT INTO web_trial_claims VALUES (?,?)', (owner, claimed['verified']))
    await ledger.grant(VerifiedGrantEvent(owner, 'trial_policy', 'TEST-web-trial-' + owner, claimed['verified'], (
        GrantSpec('image_credit', 1, PRODUCTS, bucket='trial', package_ref='web-trial-' + owner),
    ), (('policy_version', 'TEST-web-trial-1'),)), idempotency_key='web-trial:' + owner)
