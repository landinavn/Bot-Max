"""One MAX image attempt. Provider dispatch is fenced before entering the generator."""

from contextlib import asynccontextmanager
from hashlib import sha256
from uuid import uuid4

from entitlements.image_ipc import max_client, max_commit, max_failure, max_reserve, max_submit
from payment_receipts.registry import RegistryUnavailable


@asynccontextmanager
async def image_operation(owner, product, *, admin, route):
    authority = None if admin else max_client()
    if authority is None:
        yield None
        return
    from image_service import GenerationNotConfigured, ImageModerationError, UnsupportedPhotoFormatError

    operation = f'{route}:{uuid4().hex}'
    await max_reserve(authority, owner, product, operation)
    if not await max_submit(authority, owner, operation):
        raise RegistryUnavailable('The MAX image dispatch was already claimed')

    async def commit(reference, event):
        from database import count_shared_image_generation

        reserved = await max_commit(authority, owner, operation, sha256(reference.encode()).hexdigest())
        trial = await authority.call(owner, 'committed_trial', identifier=reserved.id)
        await count_shared_image_generation(owner, event, trial=trial)

    try:
        yield commit
    except Exception as error:
        definitive = isinstance(error, (GenerationNotConfigured, ImageModerationError, UnsupportedPhotoFormatError))
        await max_failure(authority, owner, operation, definitive=definitive)
        raise
