"""Strict subset of the documented Payform protocol, with a mock-only transport."""

from dataclasses import dataclass, field
from datetime import datetime
from hmac import compare_digest, digest
from html import unescape
import json
import re
from urllib.parse import parse_qsl, urlencode, quote, urlsplit
from zoneinfo import ZoneInfo

from prodamus import _kopecks, flatten_fields, parse_form_fields, sign_link_payload, sign_payload, verify_signature
from .registry import Notice, fingerprint, technical

BODY_LIMIT = 32 * 1024
CONTENT_TYPES = ('application/json', 'application/x-www-form-urlencoded')
MOCK_PAYFORM = 'https://fixture.payform.invalid/'
MOCK_BROWSER = 'https://checkout.botmax.invalid/account'
MOCK_WEBHOOK = 'https://payments.botmax.invalid/api/v1/hooks/prodamus/test-shop'
MOCK_LINK = 'https://fixture.payform.invalid/generated-fixture'
LINK_HOST = 'fixture.payform.invalid'


class InvalidNotification(ValueError):
    pass


class InvalidSignature(InvalidNotification):
    pass


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise InvalidNotification('Duplicate JSON payment field')
        obj[key] = value
    return obj


def parse_message(body, content_type):
    try:
        if content_type == 'application/json':
            data = json.loads(body.decode('utf-8'), object_pairs_hook=unique_object, parse_float=str, parse_constant=invalid_number)
        else:
            data = parse_form_fields(parse_qsl(body.decode('utf-8'), keep_blank_values=True, strict_parsing=True,
                                               encoding='utf-8', errors='strict', max_num_fields=256))
        if not isinstance(data, dict):
            raise InvalidNotification('Expected a JSON object')
        return data
    except (ValueError, TypeError, UnicodeError, RecursionError) as error:
        raise InvalidNotification('Invalid payment payload') from error


def invalid_number(value):
    raise InvalidNotification('Invalid JSON payment number')


def paid_timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9:.+T Z\-]{19,40}', value):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
        return int(timestamp.timestamp()) if timestamp.tzinfo is not None and timestamp.year >= 2000 else None
    except (ValueError, OverflowError, OSError):
        return None


def rubles(amount):
    return f'{amount // 100}.{amount % 100:02d}'


@dataclass(frozen=True)
class LinkRequest:
    endpoint: str
    idempotency_key: str
    fields: dict = field(repr=False)

    @property
    def url(self):
        return self.endpoint + '?' + urlencode(flatten_fields(self.fields), quote_via=quote)


class MockTransport:
    """Inject a local responder for timeout, error, and crash tests. No network client."""

    def __init__(self, responder=None):
        self.responder = responder

    async def send(self, request):
        if self.responder is not None:
            return await self.responder(request)
        return 200, MOCK_LINK


@dataclass(frozen=True)
class Merchant:
    merchant: str
    _webhook_key: str = field(repr=False)
    _link_key: str = field(repr=False)
    _binding_key: bytes = field(repr=False)
    form_host: str = LINK_HOST

    @classmethod
    def synthetic(cls, seed):
        return cls('test-shop', digest(seed, b'test-prodamus-webhook', 'sha256').hex(),
                   digest(seed, b'test-prodamus-links', 'sha256').hex(),
                   digest(seed, b'test-prodamus-binding', 'sha256'))

    def echo(self, purchase):
        return digest(self._binding_key, purchase.binding.encode(), 'sha256').hex()

    def matches_echo(self, purchase, value):
        return isinstance(value, str) and value.isascii() and compare_digest(value, self.echo(purchase))

    def link(self, purchase, idempotency_key, deadline):
        def return_url(status):
            return MOCK_BROWSER + '?' + urlencode({'test': 'postcard', 'checkout': purchase.order_id.removeprefix('web-'),
                                                    'return': status})
        parts = {
            'do': 'link', 'sys': 'botmax-test', 'order_id': purchase.order_id,
            'products': [{'name': purchase.name, 'price': rubles(purchase.amount), 'quantity': '1',
                          'sku': f'{purchase.version}-{purchase.package}'}],
            'currency': 'rub', 'urlReturn': return_url('cancel'), 'urlSuccess': return_url('success'),
            'urlNotification': MOCK_WEBHOOK, 'demo_mode': '1', 'payments_limit': '1', 'callbackType': 'json',
            'link_expired': datetime.fromtimestamp(deadline, ZoneInfo('Europe/Moscow')).strftime('%Y-%m-%d %H:%M'),
            '_param_binding': self.echo(purchase),
        }
        parts['sign'] = sign_link_payload(parts, self._link_key)
        return LinkRequest(MOCK_PAYFORM, idempotency_key, parts)

    def sign_fixture(self, data):
        return sign_payload(data, self._webhook_key)

    def verify(self, data, signature):
        try:
            signed = verify_signature(data, signature, self._webhook_key)
        except (TypeError, ValueError, UnicodeError, RecursionError) as error:
            raise InvalidSignature('Invalid payment signature') from error
        if not signed or set(data).intersection({'sign', 'signature', '_payform_sign'}):
            raise InvalidSignature('Invalid payment signature')
        domain = data.get('domain')
        if not isinstance(domain, str) or domain.lower().removeprefix('https://').rstrip('/') != self.form_host:
            raise InvalidSignature('Unexpected TEST payment form')
        test = data.get('is_test')
        if type(test) not in (str,int) or str(test) != '1':
            raise InvalidNotification('Only synthetic payment notices are accepted')
        # The mock deliberately requires date evidence for automated settlement.
        # A missing/ambiguous date is held, not synthesized from webhook delivery time.
        try:
            event = technical(data.get('payment_status'))
            if event not in ('success', 'order_canceled', 'order_denied'):
                return None
            order = technical(data.get('order_num'))
            receipt = technical(data.get('order_id'))
            amount = _kopecks(data.get('sum', data.get('amount')))
            if 'sum' in data and 'amount' in data and amount != _kopecks(data['amount']):
                raise ValueError('Conflicting amount fields')
            currency = technical(data.get('currency')).upper()
            products = data.get('products')
            canonical = [product_fields(p) for p in products] if isinstance(products, list) and len(products) <= 4 else None
            evidence = fingerprint(canonical, data.get('_param_binding'), data.get('_param_user_id'),
                                   data.get('_param_package_id'), data.get('_param_credits'))
            return Notice(self.merchant, receipt, order, amount, currency, paid_timestamp(data.get('date')), event, evidence)
        except (ValueError, TypeError, UnicodeError, RecursionError) as error:
            raise InvalidNotification('Invalid technical receipt fields') from error


def product_fields(product):
    if not isinstance(product, dict):
        return None
    try:
        name = product.get('name')
        count = product.get('quantity')
        if not isinstance(name, str) or len(name) > 256 or type(count) not in (str, int):
            return None
        return (unescape(name), _kopecks(product.get('price')),
                1 if str(count) in ('1', '1.0', '1.00') else 0,
                _kopecks(product['sum']) if 'sum' in product else None, product.get('sku'))
    except ValueError:
        return None


def matches_product(purchase, data, *, sku=None):
    values = data.get('products')
    if not isinstance(values, list) or len(values) != 1 or (fields := product_fields(values[0])) is None:
        return False
    name, price, quantity, total, actual_sku = fields
    return ((name, price, quantity) == (purchase.name, purchase.amount, 1)
            and total in (None, purchase.amount) and (sku is None or actual_sku == sku))


def link_response(status, body):
    if status != 200 or not isinstance(body, str) or len(body) > 4096:
        raise ValueError('Uncertain payment link outcome')
    body = body.strip()
    if body.startswith('{'):
        obj = json.loads(body, object_pairs_hook=unique_object)
        if not isinstance(obj, dict):
            raise ValueError('Invalid payment link envelope')
        body = obj.get('payment_link') or obj.get('link')
    if not isinstance(body, str) or re.search(r'[\x00-\x20\x7f\\\\]', body):
        raise ValueError('Invalid link characters')
    link = urlsplit(body)
    if (link.scheme, link.netloc) != ('https', LINK_HOST) or not link.path.startswith('/') or link.fragment:
        raise ValueError('Unexpected synthetic payment link host')
    return body
