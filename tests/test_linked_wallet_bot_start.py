import asyncio
from types import SimpleNamespace

import pytest

@pytest.mark.asyncio
@pytest.mark.parametrize('split', [False, True])
async def test_max_starts_only_the_expected_webhook_and_keeps_paid_workers(monkeypatch, split):
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock, Mock
    import bot
    import media_cleanup_alerts
    import media_dependency_inventory
    import media_lifecycle_runtime

    config = SimpleNamespace(token='synthetic', max_linking_enabled=False, prodamus_domain='fixture',
        prodamus_secret_key='synthetic', prodamus_return_url='fixture', prodamus_webhook_url='fixture',
        admin_user_id=None, bot_link='https://max.ru/example_bot', webhook_host='127.0.0.1', webhook_port=8080)
    monkeypatch.setattr(bot.Config, 'from_env', lambda: config)
    monkeypatch.setattr(bot, 'configure_logging', lambda: None)
    monkeypatch.setattr(bot.recovery, 'validate', lambda _: None)
    monkeypatch.setattr(bot.recovery, 'allowed', lambda product: product in ('song', 'musical_card'))
    monkeypatch.setattr(bot.recovery, 'credits_available', lambda: False)
    monkeypatch.setattr(bot.recovery, 'products', lambda: ())
    monkeypatch.setattr(bot, 'held', lambda: False)
    monkeypatch.setattr(bot, 'selective_recovery', lambda: False)
    monkeypatch.setattr(bot, 'prepare_bot_storage', AsyncMock(return_value=split))
    monkeypatch.setattr(media_lifecycle_runtime, 'ensure_configured', lambda: None)
    monkeypatch.setattr(media_dependency_inventory, 'install_fsm_snapshot', AsyncMock())
    monkeypatch.setattr(media_dependency_inventory, 'stop_fsm_snapshot', AsyncMock())
    monkeypatch.setattr(media_cleanup_alerts, 'enabled', lambda _: False)
    monkeypatch.setattr(bot, 'ProdamusPayments', Mock(return_value=object()))
    monkeypatch.setattr(bot, 'create_router', Mock(return_value=object()))
    audio, music = (SimpleNamespace(run=AsyncMock()) for _ in range(2))
    monkeypatch.setattr(bot, 'PaidAudioWorker', Mock(return_value=audio))
    monkeypatch.setattr(bot, 'PaidMusicalWorker', Mock(return_value=music))
    monkeypatch.setattr(bot, 'PaymentIncidentWorker', Mock(return_value=SimpleNamespace(run=AsyncMock())))
    webhook = AsyncMock(return_value=SimpleNamespace(cleanup=AsyncMock()))
    monkeypatch.setattr(bot, 'start_webhook_server', webhook)

    @asynccontextmanager
    async def transport(_):
        yield object()

    class Dispatcher:
        def __init__(self, **_):
            pass
        def register_outer_middleware(self, _):
            pass
        def include_routers(self, _):
            pass
        async def shutdown(self):
            pass
        async def start_polling(self, _):
            await asyncio.sleep(0)

    monkeypatch.setattr(bot, 'create_max_bot', transport)
    monkeypatch.setattr(bot, 'Dispatcher', Dispatcher)
    await bot.main()
    if split:
        webhook.assert_not_awaited()
        audio.run.assert_awaited_once()
        music.run.assert_awaited_once()
    else:
        webhook.assert_awaited_once()
        assert webhook.await_args.kwargs == {'audio_worker': audio, 'musical_worker': music}
