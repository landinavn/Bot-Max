"""Isolated postcard FSM. No handlers of other products are registered here."""
import asyncio
import json
import time
from uuid import uuid4

from maxapi import F
from maxapi.context.state_machine import State, StatesGroup
from maxapi.types import CallbackButton, PhotoAttachmentPayload
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

from media_share import SHARE_TEXT, share_keyboard
from media_retention import observe_delivery
from media_lifecycle_runtime import mark_completed_context
from media_retention_policy import AFTER_REMOVAL, AT_DELIVERY, BEFORE_UPLOAD, max_notice_active
import database
from postcard_design import EVENTS, STYLES, SUBJECTS, TEMPLATE_GROUPS, build_prompt
from image_service import generate_builder_postcard, validate_card_text
from private_media import retain_image_url, is_private
from legacy_image_storage import owned_delivery
from safe_logging import get_logger
from postcard_seasonal import SEASONAL_SCENES, seasonal_catalog


EVENTS, TEMPLATE_GROUPS = seasonal_catalog(EVENTS, TEMPLATE_GROUPS)

logger=get_logger(__name__)
PREFIX='pcb:'
INTRO='Давайте создадим уникальную открытку! 🎨\n✨ **Первая открытка — бесплатно!** 🎁\n\nДля какого события она нужна? 👇'
BRANCH='Отличный выбор! 🎉 У нас есть красивые готовые варианты или вы можете создать свою уникальную открытку на эту тему. Что выберете? 👇'
PHOTO='Хотите добавить на открытку фото? 📸 Вы можете загрузить свое (лицо, питомца, машину) или мы сгенерируем случайное от ИИ. ✨'
TEXT='Напишите текст, который нужно разместить на открытке (можно использовать смайлики 🤗).\n\n💡 *Совет: старайтесь писать коротко (до 40 символов), чтобы текст выглядел аккуратно.* ✍️'


class PostcardBuilderStates(StatesGroup):
    event=State(); custom_event=State(); branch=State(); photo_choice=State(); photo=State()
    subject=State(); custom_subject=State(); style=State(); details=State(); text=State(); ready=State()
    group_count=State(); group_age=State(); music_photo=State()


def keyboard(data,action,options, *, animation=False):
    b=InlineKeyboardBuilder()
    for key,label in options:
        b.row(CallbackButton(text=label,payload=f'{PREFIX}{action}:{key}:{data["token"]}'))
    if animation:
        b.row(CallbackButton(text='✨ Оживить фото',payload='cat_animation'))
    b.row(CallbackButton(text='🏠 Главное меню',payload='back_to_main'))
    return b.as_markup()


def confirmation_keyboard(key):
    return keyboard({'token':key},'action',(('confirm','✅ Всё верно, генерировать!'),('restart','🔄 Начать заново')))


def result_keyboard(key):
    return keyboard({'token':key},'action',(
        ('music','🎵 Наложить песню на открытку — 149 ₽'),
        ('music_reload','📷 Загрузить готовую открытку для песни'),
        ('confirm','📥 Получить открытку ещё раз'),('restart','✨ Создать новую открытку'),
    ), animation=True)


async def open_builder(event,context,reply):
    previous=await context.get_data()
    if previous.get('postcard_builder') and previous.get('token'):
        await database.cancel_postcard_draft(previous['token'],event.get_ids()[1])
    await context.clear()
    data=await context.update_data(postcard_builder=True,token=uuid4().hex)
    await context.set_state(PostcardBuilderStates.event)
    notice = BEFORE_UPLOAD + '\n\n' if max_notice_active('postcards', int(time.time())) else ''
    await reply(event,notice+INTRO,attachments=[keyboard(data,'event',EVENTS.items())])


def register_builder(router,*,reply,purchase,upload_image,generation_locks,admin_user_id,
                     generator=generate_builder_postcard, show_examples=None, offer_music=None):
    provider_alert_until = 0.0

    async def alert_provider(bot, category):
        nonlocal provider_alert_until
        if admin_user_id is None or category not in {'provider_billing', 'provider_quota'}:
            return
        now = time.monotonic()
        if now < provider_alert_until:
            return
        provider_alert_until = now + 900
        try:
            await bot.send_message(user_id=admin_user_id, text=(
                'MAX · генератор отклонил запрос из-за баланса или квоты. Проверьте проект OpenAI.'))
        except Exception as error:
            logger.event('request_failed', product='postcards', error=error)

    async def photo_choice(event,context,data):
        await context.set_state(PostcardBuilderStates.photo_choice)
        if data.get('template') in SEASONAL_SCENES:
            await reply(event, 'Добавьте одно фото. Для семейного портрета выберите общий снимок.',
                        attachments=[keyboard(data, 'photo', (('upload', '📸 Загрузить фото'),))])
            return
        await reply(event,PHOTO,attachments=[keyboard(data,'photo',(('upload','📸 Загрузить своё фото'),('random','✨ Сгенерировать случайное')))])

    async def after_photo(event,context,data):
        template = data.get('template')
        if template in SEASONAL_SCENES or (template or '').startswith('ny_'):
            await context.set_state(PostcardBuilderStates.group_count)
            await reply(event,'Сколько человек будет на открытке? Выберите от 1 до 6.',
                        attachments=[keyboard(data,'count',((str(n),str(n)) for n in range(1,7)))]);return
        if data.get('template'):
            await context.set_state(PostcardBuilderStates.text)
            await reply(event,TEXT)
        else:
            await context.set_state(PostcardBuilderStates.subject)
            await reply(event,'Кто или что должно быть главным на открытке? 🌟',attachments=[keyboard(data,'subject',SUBJECTS.items())])

    async def payment_needed(event,key,user):
        await reply(event,'Для генерации нужен кредит. Оплатите пакет, затем нажмите «Всё верно, генерировать!». Кредит спишется после успешной генерации.',
                    attachments=[await purchase(user)])
        await reply(event,'После оплаты продолжите эту открытку:',attachments=[confirmation_keyboard(key)])

    async def confirm(event,context,key,user):
        # The database is the authority after a restart; callback parameters never select another user.
        row=await database.get_postcard_request(key,user)
        if not row:
            await reply(event,'Этот черновик не найден. Откройте создание открыток заново.');return
        data=json.loads(row['data'])
        from entitlements.image_ipc import max_client
        from entitlements.errors import EntitlementError
        from payment_receipts.guard import PaymentAuthorizationError
        from payment_receipts.registry import RegistryUnavailable
        from postcard_recovery import recover_private_result, result_scope

        authority = max_client() if row['credit_source'] != 'admin' else None
        if row['status'] == 'submitting' and authority is not None:
            try:
                saved = await recover_private_result(user, key)
                if saved is not None:
                    await database.postcard_generated(key, user, saved)
                    row = await database.get_postcard_request(key, user)
            except Exception as exc:
                logger.event('request_failed', product='postcards', error=exc)
        if row['status'] in ('draft', 'reserved'):
            from commercial_recovery import require
            try:require('postcards')
            except Exception:
                await reply(event,'Создание открыток временно недоступно. Кредит не списан.');return
            if row['status'] == 'draft':
                try:
                    reserved = await database.reserve_postcard_credit(key, user, admin=admin_user_id == user)
                except (EntitlementError, PaymentAuthorizationError, RegistryUnavailable):
                    await reply(event,'Не удалось подтвердить доступную генерацию. Проверьте прежние заявки '
                                'или обратитесь в поддержку. Новый запрос не отправлен.')
                    return
                if not reserved:
                    await payment_needed(event,key,user);return
            await reply(event,'⏳ Генерирую открытку. Одна генерация временно зарезервирована до подтверждения результата.')
            try:
                dispatch = await database.postcard_submission(key,user)
            except (EntitlementError, PaymentAuthorizationError, RegistryUnavailable):
                dispatch = False
            if not dispatch:
                await reply(event,'Генерация ожидает сверки. Повторный запрос не отправлен.');return
            try:
                template = data.get('template')
                if template in SEASONAL_SCENES:
                    kwargs = {'seasonal_template': template, 'people_count': data['people_count'],
                              'age_group': data['age_group']}
                    prompt = SEASONAL_SCENES[template]
                else:
                    kwargs=({'newyear_template': template[3:], 'people_count':data['people_count'],
                             'age_group':data['age_group']} if (template or '').startswith('ny_') else {})
                    prompt = build_prompt(data)
                with result_scope(user, key):
                    urls=await generator(data.get('photo'),prompt,data['text'],**kwargs)
                if len(urls)!=1 or not isinstance(urls[0],str) or not (urls[0].startswith('https://') or is_private(urls[0])):
                    raise RuntimeError('Invalid generated postcard reference')
            except Exception as exc:
                from postcard_recovery import REFUSALS, classify, register_failure

                category = classify(exc)
                authority = max_client() if admin_user_id != user and row['credit_source'] != 'admin' else None
                if authority is not None:
                    try:
                        recovered = await register_failure(database.DATABASE_PATH, authority, user, key, category)
                    except Exception as recovery_error:
                        logger.event('request_failed',product='postcards',error=recovery_error)
                        recovered = 'waiting'
                    if recovered == 'closed':
                        await alert_provider(event.bot, category)
                        await reply(event,'Сервис отклонил запрос. Резерв освобождён, генерация снова доступна.',
                                    attachments=[confirmation_keyboard(key)])
                        return
                elif category in REFUSALS:
                    await database.fail_postcard_request(key,user)
                    await alert_provider(event.bot, category)
                    await reply(event,'Сервис отклонил запрос. Генерация снова доступна.',
                                attachments=[confirmation_keyboard(key)])
                    return
                await alert_provider(event.bot, category)
                logger.event('request_failed',product='postcards',error=exc)
                await reply(event,'Результат не подтверждён. Зарезервированная генерация временно недоступна '
                            'до проверки. Повторный запрос не отправлен. Номер для поддержки: '+key+'.')
                return
            try:
                await database.postcard_generated(key,user,urls[0])
            except Exception as exc:
                logger.event('request_failed',product='postcards',error=exc)
                await reply(event,'Результат ожидает сверки. Откройте эту же заявку, чтобы проверить выдачу. '
                            'Новый запрос в сервис не отправлялся.')
                return
            row=await database.get_postcard_request(key,user)
        if row['status']=='awaiting_credit':
            # Another image operation may have consumed the balance. Recover the saved result without another API call.
            try:
                if not await database.postcard_generated(key,user,row['result_url']):
                    await payment_needed(event,key,user);return
            except Exception as exc:
                logger.event('request_failed',product='postcards',error=exc)
                await reply(event,'Открытка сохранена. Повторите получение позже. '
                            'Резерв сохранён, повторной генерации не будет.')
                return
            row=await database.get_postcard_request(key,user)
        if row['status'] in ('generated','delivered'):
            from media_lifecycle_graph import _created
            from media_lifecycle_runtime import confirmed_removed, result_window_closed, retired

            created = _created(row.get('created_at'))
            expired = row['status'] == 'delivered' and result_window_closed(row['result_url'], 'postcards', key, user, created)
            if row['status'] == 'delivered' and (not row['result_url'] or expired or retired(row['result_url'])):
                removed = row['result_url'] and confirmed_removed(row['result_url'])
                warning = AFTER_REMOVAL if removed else 'Срок скачивания этой работы истёк.' if expired else ''
                await reply(event, (warning + '\n\n' if warning else '') +
                            'Откройте готовое вложение в истории MAX. Для песни можно загрузить эту открытку снова.',
                            attachments=[result_keyboard(key)])
                return
            try:
                with owned_delivery(row['result_url'],user):
                    image=await upload_image(event.bot,row['result_url'])
                notice = AT_DELIVERY if max_notice_active('postcards', created) else 'Ваша открытка готова! 🎉'
                sent = await reply(
                    event, notice + '\n\n🎵 Хотите добавить персональную песню? '
                    'Это можно сделать отдельно за 149 ₽.\n\n' + SHARE_TEXT,
                    attachments=[image, result_keyboard(key), share_keyboard()],
                )
                if sent is None:
                    raise RuntimeError('MAX did not confirm delivery')
                await observe_delivery("postcards", key, user, sent, image, inputs=(data.get('photo'),), outputs=(row['result_url'],))
                await database.postcard_delivered(key,user)
                if (await context.get_data()).get('token')==key:
                    await context.update_data(last_image_url=row['result_url'],card_text=data['text'],
                    photo={'url':data['photo']} if data.get('photo') else None,mode=data.get('template') or 'postcard_builder',
                    variants=[row['result_url']],sent_count=1)
                    await mark_completed_context(context, (data.get('photo'), row['result_url']))
            except Exception as exc:
                logger.event('request_failed',product='postcards',error=exc)
                await reply(event,'Открытка сохранена. Нажмите кнопку ещё раз — повторим только отправку, без новой генерации и списания.',attachments=[result_keyboard(key)])
        elif row['status'] in ('reserved','submitting','reconciling'):
            await reply(event,'Запрос зарегистрирован. Генерация временно зарезервирована до сверки. '
                        'Повторный запрос не отправлен. Номер для поддержки: '+key+'.')
        else:
            await reply(event,'Заявка закрыта. Резерв по ней больше не удерживается. Нажмите «Начать заново».',attachments=[confirmation_keyboard(key)])

    @router.message_callback(F.callback.payload.startswith(PREFIX))
    async def postcard_builder_callback(event,context):
        if event.message is None or event.message.recipient.chat_type!='dialog':return
        user=event.get_ids()[1]
        if user is None:return
        await event.ack(notification='Открытка')
        parts=event.callback.payload.split(':')
        if len(parts)!=4:return
        _,action,value,token=parts
        lock=generation_locks.setdefault(user,asyncio.Lock())
        if lock.locked():
            await reply(event,'Открытка уже создаётся. Пожалуйста, подождите.');return
        async with lock:
            if action=='action' and value=='confirm':
                await confirm(event,context,token,user);return
            if action == 'action' and value in {'music', 'music_reload'}:
                row = await database.get_postcard_request(token, user)
                if not row or row['status'] not in ('generated', 'delivered'):
                    await reply(event, 'Сначала получите готовую открытку.')
                    return
                from media_lifecycle_graph import _created
                from media_lifecycle_runtime import result_window_closed, retired

                expired = result_window_closed(row.get('result_url'), 'postcards', token, user, _created(row.get('created_at')))
                if value == 'music_reload' or not row.get('result_url') or expired or retired(row['result_url']):
                    await context.set_data({'music_card_request': token})
                    await context.set_state(PostcardBuilderStates.music_photo)
                    await reply(event, 'Пришлите ранее полученную открытку как одно изображение. '
                                       'Загрузка не расходует кредит. /cancel — отмена.')
                elif offer_music is not None:
                    await offer_music(event, context, row)
                return
            data=await context.get_data();state=await context.get_state()
            if data.get('token')!=token:
                # Restart is also safe for an old owned, persisted request.
                if not (action=='action' and value=='restart' and await database.get_postcard_request(token,user)):
                    await reply(event,'Кнопка устарела. Откройте создание открыток заново.');return
            if action=='action' and value=='restart':
                await open_builder(event,context,reply);return
            if action=='event' and state==PostcardBuilderStates.event and value in EVENTS:
                data=await context.update_data(event=value,event_name=EVENTS[value],template=None)
                if show_examples is not None:
                    await show_examples(event,value)
                if value=='custom':
                    await context.set_state(PostcardBuilderStates.custom_event)
                    await reply(event,'Для какого события создаём открытку? Напишите свой вариант.');return
                if value in TEMPLATE_GROUPS:
                    await context.set_state(PostcardBuilderStates.branch)
                    options=[(key,label) for label,key in TEMPLATE_GROUPS[value]]+[('custom','✨ Создать свою (Конструктор)')]
                    await reply(event,BRANCH,attachments=[keyboard(data,'template',options)]);return
                await photo_choice(event,context,data)
            elif action=='template' and state==PostcardBuilderStates.branch:
                allowed={key for _,key in TEMPLATE_GROUPS[data['event']]}
                if value not in allowed|{'custom'}:return
                data=await context.update_data(template=None if value=='custom' else value)
                await photo_choice(event,context,data)
            elif action=='photo' and state==PostcardBuilderStates.photo_choice and value in ('upload','random'):
                if value=='upload':
                    await context.set_state(PostcardBuilderStates.photo)
                    await reply(event,'📸 Пришлите одно фото изображением.');return
                if data.get('template') in SEASONAL_SCENES:
                    await photo_choice(event, context, data)
                    return
                data=await context.update_data(photo=None)
                await after_photo(event,context,data)
            elif action=='count' and state==PostcardBuilderStates.group_count and value in tuple(map(str,range(1,7))):
                data=await context.update_data(people_count=int(value))
                await context.set_state(PostcardBuilderStates.group_age)
                await reply(event,'Кто будет на открытке?',attachments=[keyboard(data,'age',(
                    ('children','Только дети'),('teen','Подростки, без взрослых'),('adult_or_mixed','Есть взрослые')))])
            elif action=='age' and state==PostcardBuilderStates.group_age and value in ('children','teen','adult_or_mixed'):
                await context.update_data(age_group=value)
                await context.set_state(PostcardBuilderStates.text)
                await reply(event,TEXT)
            elif action=='subject' and state==PostcardBuilderStates.subject and value in SUBJECTS:
                data=await context.update_data(subject=value)
                if value=='custom':
                    await context.set_state(PostcardBuilderStates.custom_subject)
                    await reply(event,'Опишите главного героя или предмет.');return
                await context.set_state(PostcardBuilderStates.style)
                await reply(event,'В каком стиле нарисуем? 🎨',attachments=[keyboard(data,'style',STYLES.items())])
            elif action=='style' and state==PostcardBuilderStates.style and value in STYLES:
                await context.update_data(style=value)
                await context.set_state(PostcardBuilderStates.details)
                await reply(event,'Добавьте детали! Что еще должно быть на фоне? (Например: воздушные шарики, блестки, зимний лес) 🌲')

    @router.message_created(PostcardBuilderStates.music_photo)
    async def postcard_music_photo(event, context):
        user = event.get_ids()[1]
        if (user is None or event.message is None or event.message.recipient.chat_type != 'dialog'
                or getattr(event.message.sender, 'is_bot', False) or offer_music is None):
            return
        lock = generation_locks.setdefault(user, asyncio.Lock())
        async with lock:
            if await context.get_state() != PostcardBuilderStates.music_photo:
                return
            token = (await context.get_data()).get('music_card_request')
            row = await database.get_postcard_request(token, user) if token else None
            if not row or row['status'] not in ('generated', 'delivered'):
                await reply(event, 'Открытка недоступна.')
                return
            photos = [item.payload for item in (event.message.body.attachments or ())
                      if item.type == 'image' and isinstance(item.payload, PhotoAttachmentPayload) and item.payload.url]
            if len(photos) != 1:
                await reply(event, 'Пришлите одну готовую открытку изображением.')
                return
            try:
                replacement = await retain_image_url(photos[0].url)
            except Exception:
                await reply(event, 'Фото не сохранилось. Попробуйте отправить его ещё раз.')
                return
            if (await context.get_data()).get('music_card_request') != token:
                return
            await offer_music(event, context, {**row, 'original_result_url': row['result_url'], 'result_url': replacement})

    @router.message_created(PostcardBuilderStates.photo)
    async def postcard_builder_photo(event,context):
        if event.message.recipient.chat_type!='dialog' or getattr(event.message.sender,'is_bot',False):return
        data=await context.get_data()
        photos=[a.payload for a in event.message.body.attachments or [] if a.type=='image' and isinstance(a.payload,PhotoAttachmentPayload)]
        if len(photos)!=1:
            await reply(event,'Пришлите одно фото изображением.');return
        try:
            from commercial_recovery import require
            require('postcards')
            photo=await retain_image_url(photos[0].url)
        except Exception as exc:
            logger.event('request_failed',product='postcards',error=exc)
            await reply(event,'Не удалось сохранить фото. Попробуйте отправить его ещё раз.');return
        data=await context.update_data(photo=photo,photo_id=str(photos[0].photo_id))
        await after_photo(event,context,data)

    @router.message_created(F.message.body.text,PostcardBuilderStates.custom_event)
    @router.message_created(F.message.body.text,PostcardBuilderStates.custom_subject)
    @router.message_created(F.message.body.text,PostcardBuilderStates.details)
    @router.message_created(F.message.body.text,PostcardBuilderStates.text)
    async def postcard_builder_text(event,context):
        if event.message.recipient.chat_type!='dialog' or getattr(event.message.sender,'is_bot',False):return
        text=(event.message.body.text or '').strip()
        if text.startswith('/'):return
        data=await context.get_data();state=await context.get_state()
        limit=200 if state==PostcardBuilderStates.text else 500
        if not text or len(text)>limit:
            await reply(event,f'Напишите от 1 до {limit} символов.');return
        if state==PostcardBuilderStates.custom_event:
            data=await context.update_data(event_name=text)
            await photo_choice(event,context,data)
        elif state==PostcardBuilderStates.custom_subject:
            data=await context.update_data(subject_custom=text)
            await context.set_state(PostcardBuilderStates.style)
            await reply(event,'В каком стиле нарисуем? 🎨',attachments=[keyboard(data,'style',STYLES.items())])
        elif state==PostcardBuilderStates.details:
            await context.update_data(details=text)
            await context.set_state(PostcardBuilderStates.text)
            await reply(event,TEXT)
        elif state==PostcardBuilderStates.text:
            validate_card_text(text)
            data=await context.update_data(text=text)
            key=uuid4().hex
            # New confirmation token invalidates all prior draft buttons in the active FSM.
            data=await context.update_data(token=key)
            await database.create_postcard_request(key,event.get_ids()[1],data)
            await context.set_state(PostcardBuilderStates.ready)
            template=data.get('template')
            name=next((label for options in TEMPLATE_GROUPS.values() for label,key in options if key==template),'Шаблон')
            summary=('Отлично! Проверьте, всё ли верно:\n'
                f'🔹 **Событие:** {data["event_name"]}\n'
                f'🔹 **Герой:** {"По фото / шаблону" if template else data.get("subject_custom") or SUBJECTS[data["subject"]]}\n'
                f'🔹 **Стиль:** {name if template else STYLES[data["style"]]}\n'
                f'🔹 **Текст:** {text}\n'
                f'🔹 **Детали:** {"По шаблону" if template else data["details"]}\n\nЗапускаем магию? ✨')
            await reply(event,summary,attachments=[confirmation_keyboard(key)])
