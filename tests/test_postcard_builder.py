"""Synthetic postcard funnel, credit ordering, durable retry and image API checks."""
import asyncio
import base64
import json
from io import BytesIO
from unittest.mock import AsyncMock

import aiosqlite
import pytest
from maxapi.context import MemoryContext
from maxapi.types import AttachmentUpload
from PIL import Image,ImageChops

import database
import handlers
import postcard_builder as builder
import image_service as service
from test_newyear_cards import make_event,function,payloads
from test_image_service import config,PNG


@pytest.fixture
async def flow(credit_db,monkeypatch):
    monkeypatch.setattr(builder,'retain_image_url',AsyncMock(side_effect=lambda u:u))
    monkeypatch.setattr(handlers,'upload_image_for_max',AsyncMock(return_value=AttachmentUpload(type='image',payload={'token':'test-result'})))
    generator=AsyncMock(return_value=['https://result.example/card.png'])
    router=handlers.create_router(builder_generator=generator)
    context=MemoryContext(chat_id=321,user_id=456)
    return router,context,generator


async def tap(flow,action,value,*,token=None,user=456):
    router,context,_=flow
    data=await context.get_data()
    e=make_event(payload=f'pcb:{action}:{value}:{token or data["token"]}',sender=user)
    await function(router,'postcard_builder_callback')(e,context)
    return e


async def write(flow,text):
    router,context,_=flow
    e=make_event(text=text)
    await function(router,'postcard_builder_text')(e,context)
    return e


async def begin(flow,event='birthday',template='mode_bday_young',photo=False):
    router,context,_=flow
    e=make_event(payload='cat_cards')
    await function(router,'category_menu')(e,context)
    assert builder.INTRO in e.bot.send_message.await_args.kwargs['text']
    await tap(flow,'event',event)
    if event in builder.TEMPLATE_GROUPS:await tap(flow,'template',template or 'custom')
    if photo:
        await tap(flow,'photo','upload')
        e=make_event(photos=('https://photo.example/source.png',))
        await function(router,'postcard_builder_photo')(e,context)
    else:await tap(flow,'photo','random')
    if not template or event not in builder.TEMPLATE_GROUPS:
        await tap(flow,'subject','animal')
        await tap(flow,'style','watercolor')
        await write(flow,'Цветы и воздушные шары')
    await write(flow,'С праздником! 🎁')
    return (await context.get_data())['token']


@pytest.mark.parametrize('event',[event for event in builder.EVENTS if event not in {"custom", "christmas"}])
async def test_all_events_require_confirmation_before_generation(flow,event):
    key=await begin(flow,event,template='mode_ny' if event=='newyear' else 'mode_bday_young')
    flow[2].assert_not_awaited()
    row=await database.get_postcard_request(key,456)
    assert row['status']=='draft' and row['event_type']==event
    assert row['is_template']==(event in builder.TEMPLATE_GROUPS)


async def test_no_credit_no_api_and_same_draft_after_payment(flow):
    key=await begin(flow)
    await tap(flow,'action','confirm')
    flow[2].assert_not_awaited()
    assert (await database.get_postcard_request(key,456))['status']=='draft'
    await database.grant_free_trial(456)
    before=(await database.get_user(456))['balance']
    async def generate(*args):
        assert (await database.get_user(456))['balance']==before
        assert (await database.get_postcard_request(key,456))['status']=='submitting'
        return ['https://result.example/card.png']
    flow[2].side_effect=generate
    await tap(flow,'action','confirm')
    assert (await database.get_user(456))['balance']==before-1
    assert (await database.get_postcard_request(key,456))['status']=='delivered'
    await tap(flow,'action','confirm')
    flow[2].assert_awaited_once()
    assert (await database.get_user(456))['balance']==before-1


async def test_failure_does_not_spend_or_repeat_unknown_request(flow):
    await database.grant_free_trial(456)
    key=await begin(flow)
    flow[2].side_effect=TimeoutError()
    await tap(flow,'action','confirm')
    await tap(flow,'action','confirm')
    flow[2].assert_awaited_once()
    assert (await database.get_user(456))['balance']==1
    assert (await database.get_postcard_request(key,456))['status']=='submitting'


async def test_definitive_rejection_preserves_credit(flow):
    await database.grant_free_trial(456)
    key=await begin(flow)
    flow[2].side_effect=service.ImageModerationError('synthetic')
    await tap(flow,'action','confirm')
    assert (await database.get_user(456))['balance']==1
    assert (await database.get_postcard_request(key,456))['status']=='failed'


async def test_cross_user_and_double_click(flow):
    await database.grant_free_trial(456)
    key=await begin(flow)
    await tap(flow,'action','confirm',user=999)
    flow[2].assert_not_awaited()
    await asyncio.gather(*(tap(flow,'action','confirm',token=key) for _ in range(3)))
    flow[2].assert_awaited_once()
    assert (await database.get_user(456))['balance']==0


async def test_restart_delivers_persisted_result_without_new_generation(flow):
    await database.grant_free_trial(456)
    key=await begin(flow,photo=True)
    await tap(flow,'action','confirm')
    await flow[1].clear()
    await tap(flow,'action','confirm',token=key)
    flow[2].assert_awaited_once()
    assert flow[2].await_args.args[0]=='https://photo.example/source.png'


async def test_constructor_custom_event_and_subject(flow):
    router,context,_=flow
    await function(router,'category_menu')(make_event(payload='cat_cards'),context)
    await tap(flow,'event','custom');await write(flow,'Годовщина')
    await tap(flow,'photo','random');await tap(flow,'subject','custom')
    await write(flow,'Красный автомобиль');await tap(flow,'style','oil')
    await write(flow,'Осенняя дорога');await write(flow,'В добрый путь!')
    data=await context.get_data();prompt=builder.build_prompt(data)
    assert data['event_name']=='Годовщина' and data['photo'] is None
    assert 'oil painting' in prompt and 'Красный автомобиль' in prompt and 'Осенняя дорога' in prompt
    flow[2].assert_not_awaited()


async def test_authorization_and_result_charge_are_atomic(credit_db):
    await database.grant_free_trial(456)
    data={'event':'birthday','template':'mode_bday_young'}
    for key in ('one','two'):await database.create_postcard_request(key,456,data)
    results=await asyncio.gather(*(database.reserve_postcard_credit(k,456) for k in ('one','two')))
    assert sum(results)==1 and (await database.get_user(456))['balance']==1
    key=('one','two')[results.index(True)]
    assert await database.postcard_submission(key,456)
    charged=await asyncio.gather(*(database.postcard_generated(key,456,'https://result.example/card.png') for _ in range(3)))
    assert sum(charged)==1 and (await database.get_user(456))['balance']==0
    assert (await database.get_user(456))['total_generations']==1


async def test_balance_race_saves_image_until_credit_available(credit_db):
    await database.grant_free_trial(456)
    await database.create_postcard_request('race',456,{'event':'mother'})
    await database.reserve_postcard_credit('race',456);await database.postcard_submission('race',456)
    await database.deduct_credit(456)
    assert not await database.postcard_generated('race',456,'https://result.example/card.png')
    assert (await database.get_postcard_request('race',456))['status']=='awaiting_credit'
    async with aiosqlite.connect(database.DATABASE_PATH) as d:
        await d.execute('UPDATE users SET balance=1 WHERE user_id=456');await d.commit()
    assert await database.postcard_generated('race',456,'https://result.example/card.png')
    assert (await database.get_user(456))['balance']==0


@pytest.mark.parametrize('text',['С праздником! 🤗','А'*41,'Длинное поздравление с праздником! '*5])
def test_builder_text_renderer_wraps_and_adds_gradient_only_below_third(text):
    image=Image.new('RGB',(1024,1536),'white');buf=BytesIO();image.save(buf,'PNG')
    result=Image.open(BytesIO(service.add_text_to_image(buf.getvalue(),text,mode='postcard_builder')))
    assert result.size==image.size
    assert ImageChops.difference(image.crop((0,0,1024,1024)),result.crop((0,0,1024,1024))).getbbox() is None
    assert ImageChops.difference(image,result).getbbox() is not None
    if len(text)>40:assert result.getpixel((0,1535))[0]<255
    else:assert result.getpixel((0,1535))==(255,255,255)


async def test_random_image_uses_generations_not_edits(config,monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    generate=AsyncMock(return_value=SimpleNamespace(http_response=SimpleNamespace(status_code=200,json=lambda:{'data':[{'b64_json':base64.b64encode(PNG).decode()}]})))
    edit=AsyncMock()
    @asynccontextmanager
    async def client(_):yield SimpleNamespace(images=SimpleNamespace(with_raw_response=SimpleNamespace(generate=generate,edit=edit)))
    monkeypatch.setattr(service,'_image_api_client',client)
    monkeypatch.setattr(service,'_download_photo',AsyncMock(side_effect=AssertionError('random image must not download a photo')))
    result=await service._generate_image_bytes(None,'Открытка',config,prompt_override='Synthetic prompt')
    assert result==[PNG];generate.assert_awaited_once();edit.assert_not_awaited()


def test_legacy_prompt_values_remain_exact():
    from pathlib import Path
    from hashlib import sha256
    from config import POSTCARD_PROMPTS,POSTCARD_TEMPLATES
    expected=json.loads((Path(__file__).parent/'fixtures/legacy_postcard_prompt_hashes.json').read_text())
    assert {k:sha256(v.encode()).hexdigest() for k,v in POSTCARD_PROMPTS.items()}==expected
    assert all(POSTCARD_TEMPLATES[k]['prompt']==v for k,v in POSTCARD_PROMPTS.items())


async def test_cancel_draft_cannot_generate_with_old_button(flow):
    key=await begin(flow)
    await function(flow[0],'cancel')(make_event(text='/cancel'),flow[1])
    await database.grant_free_trial(456)
    await tap(flow,'action','confirm',token=key)
    flow[2].assert_not_awaited()
    assert (await database.get_postcard_request(key,456))['status']=='cancelled'


async def test_newyear_existing_scene_has_group_controls(flow):
    router,context,_=flow
    await function(router,'category_menu')(make_event(payload='cat_cards'),context)
    await tap(flow,'event','newyear');await tap(flow,'template','ny_stage_stars')
    await tap(flow,'photo','random');await tap(flow,'count','3');await tap(flow,'age','children')
    await write(flow,'С Новым годом!')
    await database.grant_free_trial(456)
    await tap(flow,'action','confirm')
    assert flow[2].await_args.kwargs==dict(newyear_template='stage_stars',people_count=3,age_group='children')


async def test_database_initialization_is_additive_and_idempotent(credit_db):
    await database.grant_free_trial(456)
    await database.create_postcard_request('test-additive',456,{'event':'mother'})
    await database.init_db()
    assert (await database.get_user(456))['balance']==1
    assert (await database.get_postcard_request('test-additive',456))['event_type']=='mother'


from test_image_service import api


async def test_real_sdk_random_route_is_generations(config,api):
    route=api.post('https://api.openai.com/v1/images/generations',payload={'data':[{'b64_json':base64.b64encode(PNG).decode()}]})
    assert await service._generate_image_bytes(None,'Открытка',config,prompt_override='Synthetic prompt')==[PNG]
    assert route.call_count==1
    body=json.loads(route.calls[0].request.content)
    assert body['prompt']=='Synthetic prompt'
    assert 'image' not in body and not api.requests


@pytest.mark.parametrize('template',[None,'mode_ny','mode_bday_old'])
def test_shared_recognition_and_anatomy_rule_preserves_template(template):
    from config import POSTCARD_REFERENCE_RULES,POSTCARD_TEMPLATES
    data=dict(template=template,event_name='Праздник',subject='animal',style='3d',details='Лес',photo='https://photo.example/ref.png')
    prompt=builder.build_prompt(data)
    assert POSTCARD_REFERENCE_RULES in prompt
    for phrase in ('No extra or missing limbs','For animals','For cars','change head direction','natural smiles'):
        assert phrase in prompt
    if template:assert prompt.startswith(POSTCARD_TEMPLATES[template]['prompt'])


async def test_newyear_service_applies_same_rules_without_changing_scene(monkeypatch):
    from config import POSTCARD_REFERENCE_RULES
    store=AsyncMock(return_value=['https://result.example/card.png'])
    monkeypatch.setattr(service,'_generate_and_store',store)
    await service.generate_builder_postcard(None,'unused','Поздравляем!',newyear_template='stage_stars',people_count=2,age_group='children')
    prompt=store.await_args.kwargs['prompt_override']
    assert POSTCARD_REFERENCE_RULES in prompt and 'exactly 2 distinct people' in prompt


async def test_existing_albums_are_shown_at_entry_and_newyear_choice(credit_db,example_photos,monkeypatch):
    from test_handlers import callback_event,ready_context,dispatch_callback
    from pathlib import Path
    router=handlers.create_router();context=await ready_context()
    entry=callback_event('cat_cards')
    await dispatch_callback(router,entry,context)
    assert [Path(c.args[0].path).name for c in entry.bot.upload_media.await_args_list]==[Path(n).name for n in handlers.CATEGORY_MENUS['cat_cards'][0]]
    data=await context.get_data()
    chosen=callback_event(f'pcb:event:newyear:{data["token"]}')
    await dispatch_callback(router,chosen,context)
    assert [Path(c.args[0].path).name for c in chosen.bot.upload_media.await_args_list]==[Path(n).name for n in handlers.CATEGORY_MENUS['sub_ny'][0]]

from test_handlers import example_photos


async def test_delivery_error_reuses_saved_image_and_single_charge(flow):
    await database.grant_free_trial(456)
    key=await begin(flow)
    handlers.upload_image_for_max.side_effect=[RuntimeError('synthetic delivery error'),AttachmentUpload(type='image',payload={'token':'retried-result'})]
    await tap(flow,'action','confirm')
    assert (await database.get_postcard_request(key,456))['status']=='generated'
    assert (await database.get_user(456))['balance']==0
    await tap(flow,'action','confirm')
    assert (await database.get_postcard_request(key,456))['status']=='delivered'
    assert (await database.get_user(456))['balance']==0
    flow[2].assert_awaited_once()


def test_result_button_requests_delivery_not_a_second_generation():
    labels=[button.text for row in builder.result_keyboard('synthetic-request').payload.buttons for button in row]
    assert labels == ['🎵 Наложить песню на открытку — 149 ₽', '📷 Загрузить готовую открытку для песни',
                      '📥 Получить открытку ещё раз', '✨ Создать новую открытку', '✨ Оживить фото', '🏠 Главное меню']


@pytest.mark.parametrize('event,template,photo',[
    ('birthday','mode_bday_young',True),('wedding',None,False),('newyear',None,False)])
async def test_music_upsell_uses_finished_card_without_new_generation(flow,event,template,photo):
    await database.grant_free_trial(456)
    key=await begin(flow,event,template=template,photo=photo)
    await tap(flow,'action','confirm')
    await flow[1].clear()  # The old button still binds to the owned saved result after restart.
    await tap(flow,'action','music',token=key,user=999)
    assert not (await flow[1].get_data()).get('video_flow')
    await tap(flow,'action','music',token=key)
    data=await flow[1].get_data()
    assert data['video_product']=='upsell' and data['video_amount_kopecks']==14900
    assert data['mode'] in handlers.POSTCARD_PROMPTS
    assert data['last_image_url']==data['video_source_image']=='https://result.example/card.png'
    assert await flow[1].get_state()==handlers.PosterStates.waiting_for_video_song
    assert (await database.get_user(456))['balance']==0
    flow[2].assert_awaited_once()


async def test_music_upsell_cannot_be_started_before_card_is_ready(flow):
    key=await begin(flow)
    await tap(flow,'action','music',token=key)
    assert not (await flow[1].get_data()).get('video_flow')
    flow[2].assert_not_awaited()


async def test_existing_card_reupload_does_not_consume_a_card_credit_or_generate(flow):
    router, context, generator = flow
    await database.grant_free_trial(456)
    key = await begin(flow)
    await tap(flow, 'action', 'confirm')
    balance = (await database.get_user(456))['balance']
    await context.clear()
    await tap(flow, 'action', 'music_reload', token=key, user=999)
    assert await context.get_state() != builder.PostcardBuilderStates.music_photo
    await tap(flow, 'action', 'music_reload', token=key)
    assert await context.get_state() == builder.PostcardBuilderStates.music_photo
    url = 'https://photo.example/reuploaded.png'
    await function(router, 'postcard_music_photo')(make_event(photos=(url,)), context)
    assert (await context.get_data())['video_source_image'] == url
    assert (await context.get_data())['music_builder_request'] == key
    assert (await database.get_user(456))['balance'] == balance
    generator.assert_awaited_once()


@pytest.mark.parametrize(("event_type", "template"), [
    ("christmas", "vintagechristmascard"),
    ("newyear", "ussrcalendar2027"),
    ("newyear", "sfamilysnowglobe"),
])
async def test_max_seasonal_template_uses_existing_confirm_and_single_charge(flow, event_type, template):
    await database.grant_free_trial(456)
    router, context, provider = flow
    payload = make_event(payload="cat_cards")
    await function(router, "category_menu")(payload, context)
    await tap(flow, "event", event_type)
    await tap(flow, "template", template)
    await tap(flow, "photo", "random")
    assert await context.get_state() == builder.PostcardBuilderStates.photo_choice
    await tap(flow, "photo", "upload")
    uploaded = make_event(photos=("https://photo.example/family.png",))
    await function(router, "postcard_builder_photo")(uploaded, context)
    assert await context.get_state() == builder.PostcardBuilderStates.group_count
    await tap(flow, "count", "2")
    await tap(flow, "age", "adult_or_mixed")
    await write(flow, "С праздником!")
    key = (await context.get_data())["token"]
    provider.assert_not_awaited()
    assert (await database.get_postcard_request(key, 456))["status"] == "draft"
    await tap(flow, "action", "confirm")
    await tap(flow, "action", "confirm")
    provider.assert_awaited_once()
    assert provider.await_args.args[0] == "https://photo.example/family.png"
    assert provider.await_args.kwargs == {"seasonal_template": template, "people_count": 2, "age_group": "adult_or_mixed"}
    assert (await database.get_postcard_request(key, 456))["status"] == "delivered"
    assert (await database.get_user(456))["balance"] == 0


@pytest.mark.parametrize(("template", "keyword"), [
    ("vintagechristmascard", "candlelight"),
    ("ussrcalendar2027", "bottom 41%"),
    ("sfamilysnowglobe", "inside one large clear glass"),
])
async def test_max_seasonal_generator_applies_layout_before_legacy_storage(monkeypatch, template, keyword):
    store = AsyncMock(return_value=["https://result.example/card.png"])
    monkeypatch.setattr(service, "_generate_and_store", store)
    delivered = await service.generate_builder_postcard(
        "https://photo.example/family.png", "Scene", "С праздником!", seasonal_template=template, people_count=2,
    )
    assert delivered == store.return_value
    assert keyword in store.await_args.kwargs["prompt_override"]
    assert "exactly 2 distinct participants" in store.await_args.kwargs["prompt_override"]
    assert "С праздником!" not in store.await_args.kwargs["prompt_override"]
    assert store.await_args.kwargs["seasonal_template"] == template
    assert store.await_args.kwargs["postcard_mode"] == "postcard_builder"

    from io import BytesIO
    from PIL import Image

    picture = BytesIO()
    Image.new("RGB", (1024, 1536), "#C8AF8E").save(picture, "PNG")
    with Image.open(BytesIO(service._render_seasonal_postcard(picture.getvalue(), "С праздником!", template))) as result:
        assert result.format == "PNG"
        assert result.getpixel((512, 650)) == (200, 175, 142)
        assert result.size == (1024, 1536)
        if template == "ussrcalendar2027":
            assert result.getpixel((20, 1530)) != (200, 175, 142)
