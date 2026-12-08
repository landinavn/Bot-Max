"""Explicit, detached TEST services assembled only by the local fixture."""
from web_api.account_data.service import SyntheticAccountData
from web_api.privacy_backend import SyntheticWebPrivacy
from .core_checkout import CoreCheckout
from .postcard_privacy import PostcardPrivacy
from .postcards import Postcards
from .render import SyntheticRenderer
from .store import Store
from .trial import claim_trial


class SyntheticCommerce:
    def __init__(self, data, privacy, key, renderer, *, clock, payment_scope, image_wallet=None):
        if (type(data) is not SyntheticAccountData or type(privacy) is not SyntheticWebPrivacy
                or type(renderer) is not SyntheticRenderer or not isinstance(key, bytes) or len(key) != 32):
            raise ValueError('Detached TEST authorities are required.')
        self.data, self.web_privacy = data, privacy
        self.store = Store(data.snapshot.path, clock=clock)
        self.data.media_clock = clock
        self.service_orders = None
        self.fulfillment = None
        self.consent = PostcardPrivacy(privacy, key)
        self.payment = CoreCheckout(payment_scope, data.snapshot.path)
        self.data.payment = self.payment
        self.data.snapshot.core_orders = True
        from shared_image_wallet import SharedImageWallet, configured

        from entitlements.image_ipc import ImageClient

        if image_wallet is not None and type(image_wallet) is not ImageClient:
            raise ValueError('The split image wallet requires an authenticated local endpoint')
        if image_wallet is not None and configured(self.store.path):
            raise ValueError('A cabinet can have only one image rights authority')
        self.data.image_wallet = image_wallet
        self.finance = image_wallet or (SharedImageWallet(data.ledger) if configured(self.store.path) else data.ledger)
        self.postcards = Postcards(self.store, self.finance, self.consent, data.media, renderer)

    async def trial(self, owner):
        await claim_trial(self.store, self.data.ledger, owner, shared=self.finance is not self.data.ledger,
                          authority=self.data.image_wallet)
