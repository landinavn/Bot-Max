import time
from uuid import uuid4

from test_web_account_data import client, error, login
from test_web_postcard_commerce import package, positive_terms, simulate
from web.fixtures.account_server import make_preview

ROUTE = '/api/v1/admin/commerce'


async def test_report_checks_role_and_uses_settled_receipts(tmp_path):
    app = await make_preview(tmp_path, upload_enabled=True)
    async with client(app) as c:
        operator, _ = await login(c, app, 'studio@example.test')
    app = await make_preview(tmp_path, upload_enabled=True, admin_accounts=(operator,))
    async with client(app) as c, client(app) as buyer:
        await login(c, app, 'studio@example.test')
        _, headers = await login(buyer, app, 'empty@example.test')
        error(await buyer.get(ROUTE), 404, 'not_found')
        await positive_terms(buyer, headers)
        first = await package(buyer, headers, 'three', str(uuid4()))
        stamp = int(time.time())
        filters = {'start': stamp - 30, 'end': stamp + 30}
        reply = await c.get(ROUTE, params=filters)
        assert reply.status_code == 200 and reply.json()['sales'] == []
        assert (await simulate(buyer, headers, first)).status_code == 200
        assert (await simulate(buyer, headers, first)).status_code == 200
        response = await c.get(ROUTE, params=filters)
        assert response.status_code == 200, response.text
        assert isinstance(response.json()['max_orders'], list)
        assert response.json()['open_payment_reviews'] == []
        assert response.json()['sales'] == [
            {'channel':'web','product':'postcards','sales':1,'amount_kopecks':19900,'buyers':1},
        ]
        lines = (await c.get(ROUTE + '.csv', params=filters)).text.splitlines()
        assert lines == ['channel,product,sales,amount_kopecks,buyers', 'web,postcards,1,19900,1']
        error(await c.get(ROUTE + '?start=1&start=2&end=3'), 422, 'invalid_request')
        error(await c.get(ROUTE + '?start=4&end=3'), 422, 'invalid_report_period')

        from payment_identity import PaymentReference
        from accounts.storage import connect

        scope = app.state.payment_scope
        async with connect(scope.max_path, 3) as db:
            await db.execute('INSERT INTO users(user_id,first_start_source,yclid) VALUES(42,?,?)',
                             ('yandex_ads', 'hidden-click-id'))
            await db.execute('''INSERT INTO payment_orders(order_id,user_id,credits,amount_kopecks,product_name,
                status,provider_payment_id,paid_at) VALUES('synthetic-order',42,1,9900,'synthetic','paid','max-receipt',datetime(?,'unixepoch'))''', (stamp,))
            await db.commit()
        await scope.registry.hold(PaymentReference(scope.form.merchant_id, 'hidden-receipt'),
                                  'hidden-order', 'unverified', 'synthetic-evidence')
        review = (await c.get(ROUTE, params=filters)).json()
        assert review['open_payment_reviews'] == [{'source': 'unknown', 'count': 1}]
        assert review['max_acquisition'] == [{'source': 'yandex_ads', 'sales': 1, 'amount_kopecks': 9900}]
        assert review['after_confirmed_refunds'] == [{'channel': 'max', 'amount_kopecks': 9900},
                                                      {'channel': 'web', 'amount_kopecks': 19900}]
        assert 'hidden-receipt' not in str(review) and 'hidden-order' not in str(review)
        assert 'hidden-click-id' not in str(review) and 'max-receipt' not in str(review)
