"""Global outgoing layout, without changing button actions or the TLS transport."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from maxapi.types import CallbackButton,LinkButton,AttachmentUpload
from maxapi.utils.inline_keyboard import InlineKeyboardBuilder

from keyboard_layout import layout_rows,layout_attachments,layout_call,label_width
from max_client import Bot,SDKBot


def button(text,index=0):
    return CallbackButton(text=text,payload=f'opaque-action-{index}')


def captions(rows):return [[b.text if hasattr(b,'text') else b['text'] for b in row] for row in rows]


def test_occasion_buttons_match_two_column_mobile_layout():
    labels=['День рождения','Новый год','Доброе утро','День матери','Учителям','Тренерам','Хеллоуин','Свадьба','8 Марта','Свой вариант','🏠 Главное меню']
    rows=layout_rows([[button(label,i)] for i,label in enumerate(labels)])
    assert captions(rows)==[labels[i:i+2] for i in range(0,10,2)]+[[labels[-1]]]


def test_newyear_template_buttons_keep_long_names_readable():
    labels=['Классика','Семейный','Уютный','Зимняя сказка','Элегантный','Сцена и золотые звёзды',
            'У роскошной ёлки','Парадная лестница','✨ Создать свою (Конструктор)','🏠 Главное меню']
    rows=layout_rows([[button(label,i)] for i,label in enumerate(labels)])
    assert captions(rows)==[labels[:2],labels[2:4],[labels[4]],[labels[5]],labels[6:8],[labels[8]],[labels[9]]]


@pytest.mark.parametrize('label',['День рождения мамы — поздравление','Подтвердить\nи продолжить','🏠 Главное меню','⬅️ Назад'])
def test_wide_buttons_flush_previous_short_row(label):
    assert captions(layout_rows([[button('Да'),button(label),button('Нет'),button('Ещё')]]))==[['Да'],[label],['Нет','Ещё']]


def test_short_home_payload_stays_a_footer():
    rows=layout_rows([[button('Да')],[CallbackButton(text='Меню',payload='back_to_main')],[button('Нет')]])
    assert captions(rows)==[['Да'],['Меню'],['Нет']]


def test_no_reordering_of_links_prices_callbacks_or_button_types():
    items=[button('Да',1),LinkButton(text='Оплатить 149 ₽',url='https://payments.example/synthetic'),
           button('Длинное название для одной строки',3),button('Нет',4),button('Ещё',5)]
    original=[[item] for item in items]
    result=layout_rows(original)
    assert [b for row in result for b in row]==items
    assert all(b is items[i] for i,b in enumerate(b for row in result for b in row))
    assert result[0][1].url=='https://payments.example/synthetic'
    assert result[2][1].payload=='opaque-action-5'
    assert original==[[item] for item in items]


@pytest.mark.parametrize('as_dict',[False,True])
def test_layout_does_not_mutate_shared_keyboard_or_media(as_dict):
    keyboard=InlineKeyboardBuilder().row(button('Да')).row(button('Нет')).as_markup()
    if as_dict:keyboard=keyboard.model_dump(mode='json')
    image=AttachmentUpload(type='image',payload={'token':'synthetic-image'})
    before=deepcopy(keyboard)
    original=[image,keyboard]
    result=layout_attachments(original)
    assert original[1]==before and result is not original and result[0] is image
    rows=result[1]['payload']['buttons'] if as_dict else result[1].payload.buttons
    assert captions(rows)==[['Да','Нет']]
    assert layout_attachments(result) is result  # Idempotent at the outgoing boundary.


def test_no_keyboard_or_missing_attachments_are_unchanged():
    image=AttachmentUpload(type='image',payload={'token':'synthetic-image'})
    media=[image]
    assert layout_attachments(media) is media
    assert layout_attachments(None) is None
    empty=[];assert layout_attachments(empty) is empty
    malformed=[{'type':'inline_keyboard','payload':None}]
    assert layout_attachments(malformed) is malformed


def test_visible_width_handles_combining_marks_and_emoji():
    assert label_width('е\u0308')==label_width('ё')
    assert label_width('🎁')==label_width('🎁\ufe0f')


@pytest.mark.parametrize('method,position',[('send_message',3),('edit_message',2)])
@pytest.mark.parametrize('positional',[False,True])
async def test_common_bot_applies_layout_and_preserves_every_other_argument(monkeypatch,method,position,positional):
    parent=AsyncMock(return_value=object())
    monkeypatch.setattr(SDKBot,method,parent)
    bot=Bot('synthetic-layout-token',auto_requests=False)
    k=InlineKeyboardBuilder().row(button('Да')).row(button('Нет')).as_markup()
    kwargs={'notify':False,'sleep_after_input_media':False}
    args=(111,222,'Текст') if method=='send_message' else ('synthetic-message','Текст')
    if positional:args=(*args,[k])
    else:kwargs['attachments']=[k]
    original_kwargs=dict(kwargs)
    try:
        result=await getattr(bot,method)(*args,**kwargs)
        assert result is parent.return_value
        parent.assert_awaited_once()
        sent=parent.await_args
        attachments=sent.args[position] if positional else sent.kwargs['attachments']
        assert captions(attachments[0].payload.buttons)==[['Да','Нет']]
        assert sent.args[:position]==args[:position]
        assert sent.kwargs['notify'] is False and sent.kwargs['sleep_after_input_media'] is False
        assert kwargs==original_kwargs and len(k.payload.buttons)==2
    finally:await bot.close_session()


@pytest.mark.parametrize('method',['send_message','edit_message'])
async def test_real_sdk_serializes_layout_for_send_and_edit(monkeypatch,method):
    from maxapi.connection.base import BaseConnection
    request=AsyncMock(return_value=SimpleNamespace())
    monkeypatch.setattr(BaseConnection,'request',request)
    bot=Bot('synthetic-layout-token',auto_requests=False)
    keyboard=InlineKeyboardBuilder().row(button('Да')).row(button('Нет')).row(button('Длинное название отдельной кнопки')).as_markup()
    try:
        kwargs={'user_id':123} if method=='send_message' else {'message_id':'synthetic-message'}
        await getattr(bot,method)(text='Synthetic',attachments=[keyboard],**kwargs)
        outgoing=request.await_args.kwargs['json']
        assert captions(outgoing['attachments'][0]['payload']['buttons'])==[['Да','Нет'],['Длинное название отдельной кнопки']]
        assert outgoing['text']=='Synthetic'
        assert len(keyboard.payload.buttons)==3
    finally:await bot.close_session()


def test_positional_and_keyword_duplicate_is_not_silently_accepted():
    args=(1,2,'text',[]);kwargs={'attachments':[]}
    assert layout_call(args,kwargs,3)==(args,kwargs)
