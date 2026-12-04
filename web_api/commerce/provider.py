"""OpenAI wire contract for the loopback postcard rehearsal."""

import asyncio
import base64
from io import BytesIO
import json
from typing import Protocol

import httpx
from PIL import Image

from image_service import (
    add_text_to_image, image_edit_payload, postcard_correction_payload, postcard_prompt, validate_card_text,
)
from .upload_storage import NORMAL_LIMIT, read_checked, thread_call
from .render import VISION
from image_service import vision_board_prompt

BASE_URL = 'https://api.openai.com/v1/'
MODE = 'mode_ny'
SIZE = '1024x1536'
IMAGE_LIMIT = 8 * 1024**2
ENCODED_LIMIT = 4 * ((IMAGE_LIMIT + 2) // 3)
RESPONSE_LIMIT = ENCODED_LIMIT + 16384
STATUS_CODES = {400: 'provider_rejected', 401: 'provider_configuration', 403: 'provider_configuration',
                404: 'provider_configuration', 415: 'provider_rejected', 422: 'provider_rejected',
                429: 'provider_rate_limit'}


class EditorProvider(Protocol):
    async def correct_editor(self, text, *, owner, order, operation, authorize): ...
    async def generate_editor(self, theme, photo, text, *, owner, order, operation, authorize): ...
    async def generate_vision(self, category, photo, text, *, owner, order, operation, authorize): ...


class ProviderFailure(RuntimeError):
    def __init__(self, code, *, definitive=False):
        self.code, self.definitive = code, definitive
        super().__init__(code)


class MockOpenAI:
    """Only this exact injected HTTPX mock can be used by the Web fixture."""

    def __init__(self, transport, cpu, *, model='gpt-image-1', quality='high'):
        if type(transport) is not httpx.MockTransport or model not in {'gpt-image-1', 'gpt-image-1.5'} or quality != 'high':
            raise ValueError('An explicit TEST transport and reviewed image settings are required')
        self.transport, self.cpu, self.model, self.quality = transport, cpu, model, quality

    async def _call(self, endpoint, operation, authorize, *, maximum, seconds, **payload):
        # The final gate runs immediately before opening the paid request.
        if not await authorize():
            raise ProviderFailure('provider_blocked')
        try:
            async with asyncio.timeout(seconds), httpx.AsyncClient(
                base_url=BASE_URL, transport=self.transport, timeout=seconds,
                trust_env=False, follow_redirects=False,
                headers={'Authorization': 'Bearer TEST-only', 'Accept-Encoding': 'identity',
                         'X-Client-Request-Id': operation.key},
            ) as client, client.stream('POST', endpoint, **payload) as response:
                if response.headers.get('content-encoding', 'identity') != 'identity':
                    raise ProviderFailure('provider_invalid_response')
                advertised = response.headers.get('content-length')
                if advertised and (not advertised.isascii() or not advertised.isdigit()
                                   or len(advertised) > 10 or int(advertised) > maximum):
                    raise ProviderFailure('provider_invalid_response')
                body = bytearray()
                async for part in response.aiter_raw(chunk_size=65536) if not response.is_stream_consumed else response.aiter_bytes(65536):
                    if len(body) + len(part) > maximum:
                        raise ProviderFailure('provider_invalid_response')
                    body.extend(part)
                if advertised and int(advertised) != len(body):
                    raise ProviderFailure('provider_invalid_response')
                if response.status_code != 200:
                    code = STATUS_CODES.get(response.status_code, 'provider_unknown')
                    try:
                        detail = json.loads(body)['error']['code']
                    except (ValueError, KeyError, TypeError, RecursionError):
                        detail = None
                    definitive = response.status_code in (400, 422) and detail in ('moderation_blocked', 'invalid_image', 'invalid_request_error')
                    if detail == 'moderation_blocked':
                        code = 'provider_moderation'
                    raise ProviderFailure(code, definitive=definitive)
                if response.headers.get('content-type', '').partition(';')[0].lower() != 'application/json':
                    raise ProviderFailure('provider_invalid_response')
                return body
        except (TimeoutError, httpx.TimeoutException):
            raise ProviderFailure('provider_timeout') from None
        except httpx.HTTPError:
            raise ProviderFailure('provider_unknown') from None

    async def correct_editor(self, text, *, owner, order, operation, authorize):
        raw = await self._call('chat/completions', operation, authorize, maximum=16384, seconds=60,
                               json=postcard_correction_payload(text))
        try:
            choices = json.loads(raw)['choices']
            if len(choices) != 1 or choices[0]['finish_reason'] != 'stop' or choices[0]['message'].get('refusal'):
                raise ValueError
            corrected = choices[0]['message']['content']
            validate_card_text(corrected)
            return corrected.strip()
        except (ValueError, TypeError, KeyError, IndexError, RecursionError):
            raise ProviderFailure('provider_invalid_response') from None

    async def generate_editor(self, theme, photo, text, *, owner, order, operation, authorize):
        # Both UI presets share the approved MAX classic prompt in this rehearsal.
        async with self.cpu:
            with read_checked(photo.path, photo.version) as file:
                raw = await self._call('images/edits', operation, authorize, maximum=RESPONSE_LIMIT, seconds=300,
                    data=image_edit_payload(self.model, self.quality, postcard_prompt(MODE), SIZE),
                    files={'image': ('source.webp', file, 'image/webp')})
            return await thread_call(render_response, raw, text)


    async def generate_vision(self, category, photo, text, *, owner, order, operation, authorize):
        async with self.cpu:
            with read_checked(photo.path, photo.version) as file:
                prompt = vision_board_prompt(VISION[category] + ': ' + text)
                raw = await self._call('images/edits', operation, authorize, maximum=RESPONSE_LIMIT, seconds=300,
                    data=image_edit_payload(self.model, self.quality, prompt, SIZE),
                    files={'image': ('source.webp', file, 'image/webp')})
            return await thread_call(render_response, raw, None)


def render_response(raw, text):
    try:
        items = json.loads(raw)['data']
        if type(items) is not list or len(items) != 1:
            raise ValueError
        encoded = items[0]['b64_json']
        if not isinstance(encoded, str) or not 0 < len(encoded) <= ENCODED_LIMIT:
            raise ValueError
        # Decode in 64 KiB blocks to avoid a second full-size ASCII copy.
        png = BytesIO()
        for start in range(0, len(encoded), 65536):
            part = encoded[start:start+65536]
            if '=' in part and start + len(part) != len(encoded):
                raise ValueError
            png.write(base64.b64decode(part, validate=True))
            if png.tell() > IMAGE_LIMIT:
                raise ValueError
        del encoded, items
        png.seek(0)
        with Image.open(png, formats=['PNG']) as source:
            if source.size != (1024, 1536) or getattr(source, 'n_frames', 1) != 1:
                raise ValueError
            source.verify()
        overlay = add_text_to_image(png.getvalue(), text, mode=MODE) if text is not None else png.getvalue()
        output = BytesIO()
        with Image.open(BytesIO(overlay), formats=['PNG']) as image:
            image.save(output, format='WEBP', quality=88, method=4)
        if not 0 < output.tell() <= NORMAL_LIMIT:
            raise ValueError
        return output.getvalue()
    except (ValueError, TypeError, KeyError, IndexError, OSError, SyntaxError, RecursionError, Image.DecompressionBombError):
        raise ProviderFailure('provider_invalid_response') from None


def fixture_openai(path):
    def handle(request):
        if request.url.path == '/v1/chat/completions':
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                'message': {'content': json.loads(request.content)['messages'][1]['content']}}]})
        if request.url.path == '/v1/images/edits' and request.method == 'POST':
            output = BytesIO()
            with Image.open(path) as source:
                source.convert('RGB').resize((1024, 1536)).save(output, format='PNG')
            return httpx.Response(200, json={'data': [{'b64_json': base64.b64encode(output.getvalue()).decode()}]})
        return httpx.Response(404, json={'error': {'code': 'fixture_route'}})
    return httpx.MockTransport(handle)
