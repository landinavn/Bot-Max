"""Decode an isolated Prodamus notification without registering an HTTP route."""

from email import policy
from email.parser import BytesParser
import json
from urllib.parse import parse_qsl

from payment_identity import PaymentDecision, PaymentIdentifier
from prodamus import parse_form_fields


BODY_LIMIT = 128 * 1024
FIELD_LIMIT = 1000
CONTENT_TYPES = frozenset({'application/json', 'application/x-www-form-urlencoded', 'multipart/form-data'})


async def identify_request(request, identifier: PaymentIdentifier) -> PaymentDecision:
    decoded = await decode_request(request)
    if isinstance(decoded, PaymentDecision):
        return decoded
    return await identifier.identify(*decoded)


async def decode_request(request) -> tuple[dict, str] | PaymentDecision:
    signatures = request.headers.getall('Sign', [])
    if len(signatures) != 1:
        return PaymentDecision('rejected', 'invalid_signature')
    types = request.headers.getall('Content-Type', [])
    if len(types) != 1 or request.headers.getall('Content-Encoding', []):
        return PaymentDecision('rejected', 'unsupported_content_type')
    content_type = types[0].split(';', 1)[0].strip().lower()
    if content_type not in CONTENT_TYPES:
        return PaymentDecision('rejected', 'unsupported_content_type')
    if request.content_length is not None and request.content_length > BODY_LIMIT:
        return PaymentDecision('rejected', 'body_too_large')
    body = bytearray()
    async for chunk in request.content.iter_chunked(8192):
        if len(body) + len(chunk) > BODY_LIMIT:
            return PaymentDecision('rejected', 'body_too_large')
        body.extend(chunk)

    try:
        if content_type == 'application/json':
            data = json.loads(body.decode('utf-8'), object_pairs_hook=_unique_object,
                              parse_constant=_invalid_number)
            if not isinstance(data, dict):
                raise ValueError('Expected a JSON object')
        elif content_type == 'application/x-www-form-urlencoded':
            data = parse_form_fields(parse_qsl(
                body.decode('utf-8'), keep_blank_values=True, strict_parsing=True,
                errors='strict', max_num_fields=FIELD_LIMIT,
            ))
        else:
            data = parse_form_fields(_multipart(bytes(body), types[0]))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        return PaymentDecision('rejected', 'malformed_payload')
    return data, signatures[0]


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON field')
        result[key] = value
    return result


def _invalid_number(_):
    raise ValueError('Invalid JSON number')


def _multipart(body, content_type):
    if '\r' in content_type or '\n' in content_type:
        raise ValueError('Invalid multipart header')
    mime_header = b'Content-Type: ' + content_type.encode('ascii') + b'\r\n\r\n'
    message = BytesParser(policy=policy.default).parsebytes(mime_header + body)
    if message.defects or not message.is_multipart():
        raise ValueError('Invalid multipart boundary')
    for index, part in enumerate(message.iter_parts()):
        if (index >= FIELD_LIMIT or part.defects or part.is_multipart()
                or part.get_content_disposition() != 'form-data' or part.get_filename() is not None
                or part.get('Content-Transfer-Encoding') is not None
                or len(part.get_all('Content-Disposition', [])) != 1):
            raise ValueError('Invalid multipart field')
        name = part.get_param('name', header='content-disposition')
        if not isinstance(name, str):
            raise ValueError('Missing multipart field name')
        yield name, part.get_payload(decode=True).decode('utf-8')
