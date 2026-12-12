import httpx
import pytest
from unittest.mock import AsyncMock

import image_service
from postcard_recovery import classify, REFUSALS
from web_api.commerce.max_images import _limit_failure
from web_api.commerce.provider import ProviderFailure
from web.fixtures.account_server import make_preview
from test_web_account_data import client, login
from test_web_postcard_upload import ACCOUNT, action, prepared, rights, status, trial
from test_web_postcard_provider import openai_fixture

@pytest.mark.parametrize(("code", "category", "definitive"), [
    ("billing_hard_limit_reached", "provider_billing", True),
    ("insufficient_quota", "provider_quota", True),
    ("rate_limit_exceeded", "provider_rate_confirmed", True),
    (None, "provider_limit", False),
    ("unrecognized_proxy_error", "provider_limit", False),
])
def test_provider_429_classifies_only_explicit_codes(code, category, definitive):
    with pytest.raises(image_service.GenerationLimitError) as caught:
        image_service._raise_api_error(httpx.Response(429, json={"error":{"code":code}}))
    assert classify(caught.value) == category
    assert (category in REFUSALS) == definitive
    assert _limit_failure(caught.value).definitive == definitive


async def test_unlimited_cabinet_owner_completes_zero_balance_without_creating_credit(tmp_path):
    transport, calls = openai_fixture()
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=transport)
    async with client(app) as c:
        owner, headers = await login(c, app, "empty@example.test")
        async def allowed(account):
            return account == owner
        app.state.commerce.postcards.unlimited_owner = allowed
        draft = await prepared(c, headers)
        assert await rights(app, owner) == 0
        assert (await action(c, headers, draft)).status_code == 202
        assert await app.state.postcard_worker.tick()
        result = await status(c, draft)
        assert result["state"] == "ready", result
        assert await rights(app, owner) == 0
        assert len(calls) == 2
        assert (await action(c, headers, draft)).status_code == 202
        assert not await app.state.postcard_worker.tick()
        assert len(calls) == 2
        assert (await c.get(ACCOUNT + "/works")).json()["items"]


@pytest.mark.parametrize("definitive", [True, False])
async def test_web_settlement_releases_only_confirmed_429(tmp_path, definitive):
    transport, calls = openai_fixture()
    app = await make_preview(tmp_path, upload_enabled=True, provider_mock=True, ai_transport=transport)
    async with client(app) as c:
        owner, headers = await login(c, app, "empty@example.test")
        await trial(c, headers)
        draft = await prepared(c, headers)
        provider = app.state.commerce.postcards.editor_provider
        provider.generate_editor = AsyncMock(side_effect=ProviderFailure("provider_rate_limit", definitive=definitive))
        assert (await action(c, headers, draft)).status_code == 202
        assert await app.state.postcard_worker.tick()
        result = await status(c, draft)
        assert result["state"] == ("blocked" if definitive else "unknown"), result
        assert await rights(app, owner) == (1 if definitive else 0)
        assert (await action(c, headers, draft)).status_code == 202
        assert not await app.state.postcard_worker.tick()
        provider.generate_editor.assert_awaited_once()


async def test_unlimited_requires_existing_role_and_verified_owner_email():
    from types import SimpleNamespace
    from web_api.commerce.working import WEB_GENERATION_OWNER, WorkingCommerce
    email = AsyncMock(return_value=WEB_GENERATION_OWNER)
    backend = SimpleNamespace(
        cabinet=SimpleNamespace(administrators=frozenset({WEB_GENERATION_OWNER}), email=email),
        admin_accounts=frozenset({"owner"}), allows_account=AsyncMock(return_value=True))
    assert await WorkingCommerce.unlimited_owner(backend, "owner") is True
    assert await WorkingCommerce.unlimited_owner(backend, "ordinary") is False
    email.return_value = None
    assert await WorkingCommerce.unlimited_owner(backend, "owner") is False
    email.return_value = "other@example.test"
    assert await WorkingCommerce.unlimited_owner(backend, "owner") is False


def test_catalogue_reuses_all_max_packages_and_current_discount():
    from generation_packages import PACKAGES
    from web_payment_checkout import friday, image_offers
    import calendar
    baseline = calendar.timegm((2026, 12, 12, 10, 0, 0))
    now = image_offers(baseline)
    assert {v.credits:v.amount_kopecks for v in now.values()} == {k:v[0] for k,v in PACKAGES.items()}
    active_time = calendar.timegm((2026, 12, 11, 10, 0, 0))
    if friday.active(active_time):
        expected = {k:friday.discount(v[0]) for k,v in PACKAGES.items()}
        assert {v.credits:v.amount_kopecks for v in image_offers(active_time).values()} == expected
