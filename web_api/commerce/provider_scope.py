"""Bind paid Web work to the existing private media owner and product."""

from contextlib import contextmanager
import re
from urllib.parse import urlsplit

from commercial_recovery import product_scope
from media_policy import PolicyStore, policy_scope, select_policy
from private_media import Access, Owner, is_signed_url, media_scope
from web_api.security import APIError

DNS_NAME = re.compile(r'(?:[a-z][a-z0-9-]*\.)+[a-z][a-z0-9-]*')


def approved_hosts(values):
    hosts = frozenset(values)
    if not hosts or any(not isinstance(host, str) or not DNS_NAME.fullmatch(host) for host in hosts):
        raise ValueError('Specify exact approved HTTPS hosts')
    return hosts


def check_provider_url(value, hosts, *, signed=False):
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == 'https' and parsed.hostname in hosts and parsed.port in (None, 443)
                 and not parsed.username and not parsed.password and not parsed.fragment and bool(parsed.path))
    except (TypeError, ValueError):
        valid = False
    if not valid or (signed and not is_signed_url(value)):
        raise APIError(409, 'unverified_provider_host')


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
