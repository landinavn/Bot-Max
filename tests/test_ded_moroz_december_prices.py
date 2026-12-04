"""December 2026 quotes, invoice compatibility and shared example copy."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import database
import ded_moroz_sales as sales


def stamp(day,hour=0,minute=0,second=0):
    return datetime(2026,12,day,hour,minute,second,tzinfo=ZoneInfo('Europe/Moscow')).timestamp()


@pytest.mark.parametrize('day,hour,minute,second,expected',[
    (1,23,59,59,199000),(2,0,0,0,79000),(10,23,59,59,79000),
    (11,0,0,0,99000),(30,23,59,59,99000),(31,0,0,0,199000),
])
@pytest.mark.parametrize('price',[sales.price_at,sales.family_price_at])
def test_exact_moscow_price_boundaries(price,day,hour,minute,second,expected):
    assert price(stamp(day,hour,minute,second))==expected


@pytest.mark.parametrize('variant,count',[('single',None),('family',2),('family',6)])
async def test_new_quotes_payment_and_previous_invoice_are_preserved(credit_db,monkeypatch,variant,count):
    monkeypatch.setenv('DED_MOROZ_PUBLIC_ENABLED','1')
    monkeypatch.setattr(database,'_now_ts',lambda:stamp(1))
    old=await sales.checkout(123,variant=variant,children_count=count)
    assert old['amount_kopecks']==199000
    monkeypatch.setattr(database,'_now_ts',lambda:stamp(2))
    early=await sales.checkout(123,variant=variant,children_count=count)
    assert early['amount_kopecks']==79000
    assert early==await sales.checkout(123,variant=variant,children_count=count)
    assert early['package_id']==('ded_moroz_family_' if count else 'ded_moroz_')+'790'
    sales.validate_order(early)
    monkeypatch.setattr(database,'_now_ts',lambda:stamp(11))
    later=await sales.checkout(123,variant=variant,children_count=count)
    assert later['amount_kopecks']==99000
    assert len({r['order_id'] for r in (old,early,later)})==3
    for n,row in enumerate((old,early,later)):
        assert (await sales.payment(row['order_id']))['amount_kopecks']==row['amount_kopecks']
        assert await sales.mark_paid(row['order_id'],f'synthetic-december-{n}')
        assert not await sales.mark_paid(row['order_id'],f'synthetic-december-{n}')
        assert (await sales.payment(row['order_id']))['claimed_id']


@pytest.mark.parametrize('day',[2,10,11,30])
def test_family_copy_has_no_expired_november_price(day):
    text=sales.family_price_text(stamp(day))
    assert '2–10 декабря — 790 ₽' in text
    assert '11–30 декабря — 990 ₽' in text
    assert 'ноября' not in text
    assert '1990' not in text


from urllib.parse import parse_qsl,urlsplit
from prodamus import parse_form_fields
from test_prodamus import payments,payment_config,client,post_notification


@pytest.mark.parametrize('day,amount',[(2,790),(11,990)])
@pytest.mark.parametrize('variant,count',[('single',None),('family',3)])
async def test_new_price_signed_receipt(credit_db,payments,client,monkeypatch,day,amount,variant,count):
    monkeypatch.setattr(database,'_now_ts',lambda:stamp(day))
    row=await sales.checkout(123,variant=variant,children_count=count)
    link=await payments.create_payment_link(123,order_id=row['order_id'],amount=amount,description=row['product_name'])
    form=parse_form_fields(parse_qsl(urlsplit(link).query,keep_blank_values=True))
    data={'order_num':row['order_id'],'order_id':f'synthetic-{day}-{variant}','sum':f'{amount}.00',
          'currency':'rub','payment_status':'success','products':form['products'],
          '_param_user_id':'123','_param_credits':'0','_param_package_id':row['package_id']}
    for _ in range(2):
        assert (await post_notification(client,data)).status==200
    paid=await sales.payment(row['order_id'])
    assert paid['status']=='paid' and paid['claimed_id']
    assert (await database.get_user(123))['balance']==0
    assert (await database.get_user(123))['total_purchases']==1
