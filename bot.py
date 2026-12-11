"""Запуск бота: python bot.py. Long polling используется для разработки."""
from safe_logging import get_logger

import asyncio
import logging
import os

from maxapi import Dispatcher
from maxapi.context import MemoryContext
from maxapi.context.isolation import SimpleEventIsolation

from config import Config
import commercial_recovery as recovery
from max_client import MaxAPIConnector, create_max_bot
from database import init_db, prepare_bot_storage
from emergency_hold import EmergencyHoldMiddleware, held
from service_recovery import ServiceRecoveryMiddleware, enabled as selective_recovery
from handlers import create_router
from prodamus import ProdamusPayments
from webhook import start_webhook_server
from audio_orders import PaidAudioWorker
from musical_orders import PaidMusicalWorker
from cartoon_orders import PaidCartoonWorker
from photo_orders import PaidPhotoWorker
from promo_service import PromoOfferWorker
from animation_orders import PaidAnimationWorker
from payment_incidents import PaymentIncidentWorker
from multstudio.bootstrap import configure as configure_studio

logger = get_logger(__name__)


def configure_logging() -> None:
    from safe_logging import install_safe_logging
    install_safe_logging()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    install_safe_logging()


async def main() -> None:
    configure_logging()
    config = Config.from_env()
    try:
        recovery.validate(config)
    except ValueError as error:
        os.environ[recovery.SETTING] = ''
        logger.event('preflight_failed', level=logging.ERROR, product='max', error=error)
    emergency_hold = held()
    pause_workers = emergency_hold or selective_recovery()
    split_payment = await prepare_bot_storage(initialize=init_db)
    from media_lifecycle_runtime import LifecycleFenceMiddleware, ensure_configured
    from max_subject_requests import SubjectRestrictionMiddleware, install as install_subject_requests
    from database import DATABASE_PATH

    if DATABASE_PATH.exists():
        await install_subject_requests(DATABASE_PATH)

    ensure_configured()
    payments = None
    if any((config.prodamus_domain, config.prodamus_secret_key,
            config.prodamus_return_url, config.prodamus_webhook_url)):
        try:
            payments = ProdamusPayments(config)
        except ValueError as exc:
            logger.error("Ошибка настройки Prodamus: %s", exc)
            raise
    async with create_max_bot(config.token) as bot:
        dispatcher = Dispatcher(
            storage=MemoryContext,
            use_create_task=True,
            event_isolation=SimpleEventIsolation(),
        )
        from media_dependency_inventory import install_fsm_snapshot, stop_fsm_snapshot
        from private_media import MediaScopeMiddleware
        dispatcher.register_outer_middleware(LifecycleFenceMiddleware())
        dispatcher.register_outer_middleware(SubjectRestrictionMiddleware())
        dispatcher.register_outer_middleware(EmergencyHoldMiddleware(config))
        dispatcher.register_outer_middleware(ServiceRecoveryMiddleware(config))
        dispatcher.register_outer_middleware(MediaScopeMiddleware())
        dispatcher.register_outer_middleware(recovery.CommercialMiddleware())
        working_documents = os.environ.get('PRIVACY_MAX_WORKING_UI_REGISTRY', '').strip()
        if working_documents:
            from privacy.max_handlers import register_working_max_privacy
            from pathlib import Path

            register_working_max_privacy(dispatcher, Path(working_documents))
        elif os.environ.get('PRIVACY_ENABLED', '').strip().lower() == 'true':
            from privacy.max_handlers import register_max_privacy
            register_max_privacy(dispatcher)
        if config.max_linking_enabled:
            from account_linking.bootstrap import configure as configure_linking
            configure_linking(dispatcher, config)
        studio_worker = None
        try:
            if not pause_workers and recovery.allowed('multstudio'):
                studio_worker = await configure_studio(bot, dispatcher, config)
        except Exception as exc:
            logger.warning('Мультстудия отключена из-за ошибки настройки (%s); основной бот продолжает работу.', type(exc).__name__)
        dispatcher.include_routers(create_router(payments=payments, admin_user_id=config.admin_user_id, bot_link=config.bot_link))
        webhook_runner = None
        audio_task = None
        musical_task = None
        cartoon_task = None
        photo_task = None
        promo_task = None
        animation_task = None
        payment_incident_task = None
        cleanup_alert_task = None
        postcard_recovery_task = None
        studio_task = None
        dm_task = None
        musical_worker = PaidMusicalWorker(bot, bot_link=config.bot_link,admin_user_id=config.admin_user_id)
        audio_worker = PaidAudioWorker(bot, payments=payments, admin_user_id=config.admin_user_id)
        fsm_inventory = await install_fsm_snapshot(dispatcher)
        try:
            if not pause_workers and recovery.allowed('ded_moroz') and config.admin_user_id is not None:
                from ded_moroz import Worker as DedMorozWorker
                dm_task = asyncio.create_task(DedMorozWorker(bot,config.admin_user_id,config).run())
            if studio_worker is not None:
                studio_task = asyncio.create_task(studio_worker.run())
            if payments is not None and not split_payment:
                webhook_runner = await start_webhook_server(
                    payments, config.webhook_host, config.webhook_port,
                    audio_worker=audio_worker if not pause_workers and recovery.allowed('song') else None,
                    musical_worker=musical_worker if not pause_workers and recovery.allowed('musical_card') else None,
                )
            elif not pause_workers:
                if recovery.allowed('song'):
                    audio_task = asyncio.create_task(audio_worker.run())
                if recovery.allowed('musical_card'):
                    musical_task = asyncio.create_task(musical_worker.run())
            if not pause_workers:
                if recovery.allowed('cartoon'):
                    cartoon_task = asyncio.create_task(PaidCartoonWorker(bot).run())
                if recovery.allowed('photosession'):
                    photo_task = asyncio.create_task(PaidPhotoWorker(bot, admin_user_id=config.admin_user_id).run())
                if recovery.credits_available() or recovery.products():
                    promo_task = asyncio.create_task(PromoOfferWorker(bot,admin_user_id=config.admin_user_id).run())
                if recovery.allowed('animation'):
                    animation_task = asyncio.create_task(PaidAnimationWorker(bot,admin_user_id=config.admin_user_id).run())
            payment_incident_task = asyncio.create_task(PaymentIncidentWorker(bot, admin_user_id=config.admin_user_id).run())
            from media_cleanup_alerts import enabled as alerts_enabled, run as cleanup_alerts

            if alerts_enabled(config.admin_user_id):
                cleanup_alert_task = asyncio.create_task(cleanup_alerts(bot, config.admin_user_id))
            from entitlements.image_ipc import max_client

            authority = max_client() if split_payment and not emergency_hold else None
            if authority is not None:
                from postcard_recovery import run_worker

                postcard_recovery_task = asyncio.create_task(run_worker(DATABASE_PATH, authority, bot, config.admin_user_id))
            logger.info("Запуск получения обновлений MAX.")
            await dispatcher.start_polling(bot)
        finally:
            try:
                if postcard_recovery_task is not None:
                    postcard_recovery_task.cancel()
                    await asyncio.gather(postcard_recovery_task, return_exceptions=True)
                if cleanup_alert_task is not None:
                    cleanup_alert_task.cancel()
                    await asyncio.gather(cleanup_alert_task, return_exceptions=True)
                if dm_task is not None:
                    dm_task.cancel()
                    try:
                        await dm_task
                    except asyncio.CancelledError:
                        pass
                if studio_task is not None:
                    studio_task.cancel()
                    try:
                        await studio_task
                    except asyncio.CancelledError:
                        pass
                if payment_incident_task is not None:
                    payment_incident_task.cancel()
                    try:
                        await payment_incident_task
                    except asyncio.CancelledError:
                        pass
                if animation_task is not None:
                    animation_task.cancel()
                    try:
                        await animation_task
                    except asyncio.CancelledError:
                        pass
                if promo_task is not None:
                    promo_task.cancel()
                    try:
                        await promo_task
                    except asyncio.CancelledError:
                        pass
                if photo_task is not None:
                    photo_task.cancel()
                    try:
                        await photo_task
                    except asyncio.CancelledError:
                        pass
                if cartoon_task is not None:
                    cartoon_task.cancel()
                    try:
                        await cartoon_task
                    except asyncio.CancelledError:
                        pass
                if musical_task is not None:
                    musical_task.cancel()
                    try:
                        await musical_task
                    except asyncio.CancelledError:
                        pass
                if audio_task is not None:
                    audio_task.cancel()
                    try:
                        await audio_task
                    except asyncio.CancelledError:
                        pass
                if webhook_runner is not None:
                    await webhook_runner.cleanup()
            finally:
                try:
                    await stop_fsm_snapshot(fsm_inventory)
                finally:
                    await dispatcher.shutdown()


if __name__ == "__main__":
    configure_logging()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.error("Бот остановлен из-за ошибки: %s", exc, exc_info=True)
        raise SystemExit(1) from None
