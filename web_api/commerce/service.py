"""Explicit, detached TEST services assembled only by the local fixture."""
from web_api.account_data.service import SyntheticAccountData
from web_api.privacy_backend import SyntheticWebPrivacy
from .payment import SyntheticPayment
from .postcard_privacy import PostcardPrivacy
from .postcards import Postcards
from .render import SyntheticRenderer
from .store import Store
from .trial import claim_trial


class SyntheticCommerce:
    def __init__(self, data, privacy, key, renderer, *, clock):
        if (type(data) is not SyntheticAccountData or type(privacy) is not SyntheticWebPrivacy
                or type(renderer) is not SyntheticRenderer or not isinstance(key, bytes) or len(key) != 32):
            raise ValueError('Detached TEST authorities are required.')
        self.data, self.web_privacy = data, privacy
        self.store = Store(data.snapshot.path, clock=clock)
        self.consent = PostcardPrivacy(privacy, key)
        self.payment = SyntheticPayment(self.store, data.ledger, key)
        self.postcards = Postcards(self.store, data.ledger, self.consent, data.media, renderer)

    async def trial(self, owner):
        await claim_trial(self.store, self.data.ledger, owner)
