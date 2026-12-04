"""Bind paid Web work to the existing private media owner and product."""

from contextlib import contextmanager

from commercial_recovery import product_scope
from media_policy import PolicyStore, policy_scope, select_policy
from private_media import Access, Owner, media_scope
from web_api.security import APIError


@contextmanager
def generation_scope(config, owner, order, operation, product):
    subject = Owner('account', owner)
    access = Access(subject, role='service', order_id=order, entitlements=frozenset({order}),
                    private_required=True)
    policy = select_policy(config, subject, product, operation, private_required=True)
    if policy.mode != 'private':
        raise APIError(409, 'web_media_unavailable')
    PolicyStore(config).bind(policy)
    with product_scope(product), policy_scope(policy), media_scope(access):
        yield
