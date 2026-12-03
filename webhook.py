"""Асинхронный endpoint Prodamus; подтверждение только после коммита SQLite."""
from safe_logging import get_logger

import asyncio
import json
import logging
import sqlite3
from urllib.parse import parse_qsl

from aiohttp import web

from database import mark_photo_paid, mark_cartoon_paid, add_credits, mark_audio_paid, mark_musical_paid
from database import mark_animation_paid
from prodamus import ProdamusPayments, parse_form_fields, verify_signature
from payment_incidents import record_payment_incident, resolve_payment_incident
from payment_receipts.guard import PaymentAuthorizationError

logger = get_logger(__name__)


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Дублирующееся поле JSON.")
        result[key] = value
    return result


def create_webhook_app(payments: ProdamusPayments, *, audio_worker=None, musical_worker=None, synthetic_settlement=None, live_settlement=None) -> web.Application:
    app = web.Application(client_max_size=128 * 1024)
    if synthetic_settlement is not None:
        from payment_receipts.settlement import SyntheticSettlement
        if live_settlement is not None or type(synthetic_settlement) is not SyntheticSettlement or any(
            worker is not None for worker in (audio_worker, musical_worker)
        ):
            raise ValueError('Only an isolated synthetic payment scope is supported')
        app.router.add_post('/prodamus/webhook', synthetic_settlement.webhook)
        return app

    for worker in (audio_worker, musical_worker):
        if worker is not None:
            async def worker_context(app, worker=worker):
                task = asyncio.create_task(worker.run())
                yield
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            app.cleanup_ctx.append(worker_context)

    if live_settlement is not None:
        from payment_receipts.live import LiveSettlement

        if type(live_settlement) is not LiveSettlement:
            raise ValueError('Expected the provisioned live payment authority')
        live_settlement.verify_form(payments)
        app.router.add_post('/prodamus/webhook', live_settlement.webhook)
        return app

    async def payment_webhook(request: web.Request) -> web.Response:
        logger.info("HTTP POST Prodamus: уведомление об оплате.")
        if request.content_type not in {
            "application/x-www-form-urlencoded", "multipart/form-data", "application/json",
        }:
            return web.Response(status=415, text="Unsupported content type")
        signed_success = False
        async def accepted_payment(payment_id):
            await resolve_payment_incident(payment_id)
            return web.Response(text='OK')

        try:
            if request.content_type == "application/json":
                data = json.loads(await request.text(), object_pairs_hook=_unique_object)
                if not isinstance(data, dict):
                    raise ValueError("Ожидается объект JSON.")
            elif request.content_type == "multipart/form-data":
                data = parse_form_fields((await request.post()).items())
            else:
                fields = parse_qsl(
                    await request.text(), keep_blank_values=True, strict_parsing=True,
                    errors="strict", max_num_fields=1000,
                )
                data = parse_form_fields(fields)
            if not verify_signature(data, request.headers.get("Sign", ""), payments.secret):
                logger.error("Prodamus: неверная подпись уведомления.")
                return web.Response(status=403, text="Invalid signature")
            if str(data.get("is_test", "0")) == "1":
                logger.info("Prodamus: тестовое уведомление, баланс не изменён.")
                return web.Response(text="OK")
            if data.get("payment_status") != "success":
                logger.info("Prodamus: уведомление без успешной оплаты пропущено.")
                return web.Response(text="OK")
            signed_success = True
            order, payment_id = await payments.validate_payment(data)
            if order.get('order_type')=='ded_moroz':
                from ded_moroz_sales import mark_paid
                await mark_paid(order['order_id'],payment_id)
                return await accepted_payment(payment_id)
            if order.get('order_type') == 'animation':
                accepted = await mark_animation_paid(order['order_id'], payment_id)
                logger.info('Prodamus: %s.', 'пакет оживления фото оплачен' if accepted else 'повтор оплаты оживления фото')
                return await accepted_payment(payment_id)
            if order.get('order_type') == 'photo':
                accepted = await mark_photo_paid(order['order_id'], payment_id)
                logger.info('Prodamus: %s.', 'фотозаказ оплачен' if accepted else 'повтор оплаты фотозаказа')
                return await accepted_payment(payment_id)
            if order.get('order_type') == 'cartoon':
                accepted = await mark_cartoon_paid(order['order_id'], payment_id)
                logger.info('Prodamus: %s.', 'мульт-заказ оплачен, запрос фото в очереди' if accepted else 'повтор оплаты мульт-заказа')
                return await accepted_payment(payment_id)
            if order.get('order_type') == 'musical':
                accepted = await mark_musical_paid(order['order_id'], payment_id)
                logger.info('Prodamus: %s.', 'музыкальный заказ сохранён в очереди' if accepted else 'повтор оплаты музыкального заказа')
                return await accepted_payment(payment_id)
            if order.get('order_type') == 'audio':
                accepted = await mark_audio_paid(order['order_id'], payment_id)
                logger.info('Prodamus: %s.', 'аудиозаказ сохранён в очереди' if accepted else 'повтор оплаты аудиозаказа')
                return await accepted_payment(payment_id)
            # add_credits увеличивает total_purchases и buy_<credits> по проверенному
            # заказу в той же транзакции: повтор webhook не увеличивает счётчики.
            credited = await add_credits(
                order["user_id"], order["credits"],
                payment_order_id=order["order_id"], provider_payment_id=payment_id,
            )
            logger.info("Prodamus: %s.", "кредиты начислены" if credited else "повтор уведомления")
            return await accepted_payment(payment_id)
        except PaymentAuthorizationError:
            logger.error('Prodamus: начисление требует обязательного платёжного реестра.')
            return web.Response(status=503, text='Please retry')
        except (ValueError, TypeError, UnicodeError, RecursionError, sqlite3.IntegrityError) as exc:
            if signed_success:
                try:
                    incident = await record_payment_incident(data, exc)
                except sqlite3.Error:
                    logger.error('Prodamus: не удалось сохранить проблему оплаты; требуется повтор уведомления.')
                    return web.Response(status=503, text='Please retry')
                logger.event('payment_incident', level=logging.ERROR, product='payment')
            else:
                logger.error("Prodamus: уведомление не соответствует сохранённому заказу или формату.")
            return web.Response(status=400, text="Invalid payment data")
        except sqlite3.Error:
            logger.error("Prodamus: ошибка SQLite, уведомление необходимо повторить.")
            return web.Response(status=503, text="Please retry")

    app.router.add_post("/prodamus/webhook", payment_webhook)
    return app


async def start_webhook_server(
    payments: ProdamusPayments, host: str, port: int, *, audio_worker=None, musical_worker=None, live_settlement=None,
) -> web.AppRunner:
    if live_settlement is not None:
        await live_settlement._verify_scope()
    app = create_webhook_app(payments, audio_worker=audio_worker, musical_worker=musical_worker,
                             live_settlement=live_settlement)
    runner = web.AppRunner(app, access_log=None)
    try:
        await runner.setup()
        await web.TCPSite(runner, host, port).start()
    except BaseException:
        await runner.cleanup()
        raise
    logger.info("HTTP endpoint Prodamus запущен на порту %d.", port)
    return runner
