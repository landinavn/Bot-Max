"""One explicit TEST claim. A verified MAX association requires separate policy."""

from accounts.storage import connect
from entitlements.models import GrantSpec, VerifiedGrantEvent
from entitlements.repository import one
from web_api.security import APIError
from .catalog import PRODUCTS


async def eligible_for_trial(store, owner, *, shared=False, authority=None):
    if authority is not None:
        return await authority.call(owner, 'trial', claim=False)
    async with connect(store.path, 3, readonly=True) as db:
        await db.execute('BEGIN')
        claimed = await one(db, """SELECT 1 FROM web_trial_claims WHERE owner=?
            UNION ALL SELECT 1 FROM entitlement_grants WHERE account_id=? AND kind='image_credit' AND bucket='trial'
            LIMIT 1""", (owner, owner))
        linked = await one(db, "SELECT provider_subject AS subject FROM account_identities WHERE account_id=? AND provider='max' AND verified_at IS NOT NULL", (owner,))
        if claimed:
            return False
        if linked is None:
            return True
        if shared:
            from shared_image_wallet import max_link

            legacy = await one(db, 'SELECT free_trial_used FROM users WHERE user_id=?', (await max_link(db, owner),))
            return legacy is not None and legacy['free_trial_used'] == 0
        return False

async def claim_trial(store, ledger, owner, *, shared=False, authority=None):
    if authority is not None:
        if not await authority.call(owner, 'trial', claim=True):
            raise APIError(409, 'trial_unavailable')
        return
    async with store.write() as db:
        claimed = await one(db, 'SELECT verified FROM web_trial_claims WHERE owner=?', (owner,))
        if claimed is None:
            linked = await one(db, """SELECT 1 FROM account_identities
                WHERE account_id=? AND provider='max' AND verified_at IS NOT NULL""", (owner,))
            prior = await one(db, """SELECT 1 FROM entitlement_grants
                WHERE account_id=? AND kind='image_credit' AND bucket='trial'""", (owner,))
            if linked and shared and prior is None:
                from shared_image_wallet import max_link

                changed = await db.execute('UPDATE users SET free_trial_used=1,balance=balance+1 WHERE user_id=? AND free_trial_used=0',
                                           (await max_link(db, owner),))
                if changed.rowcount == 1:
                    return
            if linked or prior:
                raise APIError(409, 'trial_unavailable')
            claimed = {'verified': store.now()}
            await db.execute('INSERT INTO web_trial_claims VALUES (?,?)', (owner, claimed['verified']))
        event = VerifiedGrantEvent(owner, 'trial_policy', 'TEST-web-trial-' + owner, claimed['verified'], (
            GrantSpec('image_credit', 1, PRODUCTS, bucket='trial', package_ref='web-trial-' + owner),
        ), (('policy_version', 'TEST-web-trial-1'),))
        await ledger._grant_in(db, event, owner, 'web-trial:' + owner)
