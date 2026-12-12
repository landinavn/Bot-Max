from dataclasses import replace

import httpx
import pytest

from test_account_linking import link_env
from test_max_link_api import ORIGIN, logged
from web_api.app import create_app
from web_api.articles import ArticleStore, initialize
from web_api.config import APISettings


PREFIX = '/api/v1/admin/articles'


@pytest.mark.asyncio
async def test_article_role_revision_export_and_stable_url(tmp_path, link_env):
    settings = APISettings(database=link_env.path, secret=link_env.auth.settings.secret, environment='test')
    first = create_app(settings, sender=link_env.sender, auth_settings=link_env.auth.settings, clock=link_env.clock)

    def client(app):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=('203.0.113.1', 17)), base_url=ORIGIN)

    async with client(first) as setup:
        headers = await logged(setup, link_env)
        admin_session = dict(setup.cookies)
        admin_id = (await setup.get('/api/v1/me')).json()['id']
        assert (await setup.get(PREFIX)).status_code == 404

    private = tmp_path / 'articles'
    private.mkdir(mode=0o700)
    path = private / 'content.sqlite3'
    initialize(path)
    chosen = replace(settings, article_database=path, article_editors=(admin_id,))
    app = create_app(chosen, sender=link_env.sender, auth_settings=link_env.auth.settings, clock=link_env.clock)
    store = ArticleStore(path)
    draft = dict(slug='new-guide', title='Синтетическое руководство', seoTitle='Подарок в семье — руководство',
                 description='Синтетический текст для проверки публикации статьи в индексируемой сборке.',
                 cover='/media/hero/og-cover.png',
                 sections=[dict(heading='Первый раздел', text=('Текст редакции. ' * 8).strip()),
                           dict(heading='Второй раздел', text=('Поздравление. ' * 8).strip())], products=['/vision-board'])

    async with client(app) as admin, client(app) as viewer:
        assert (await viewer.get(PREFIX)).status_code == 401
        await logged(viewer, link_env, 'viewer@example.test')
        assert (await viewer.get(PREFIX)).status_code == 404
        assert (await viewer.post(PREFIX, headers={'Origin': ORIGIN}, json={'draft': draft, 'revision': 0})).status_code == 404
        admin.cookies.update(admin_session)
        assert (await admin.post(PREFIX, headers={'Origin': ORIGIN}, json={'draft': draft, 'revision': 0})).status_code == 403
        assert (await admin.post(PREFIX, headers=headers, json={'draft': {**draft, 'cover': '/account/works/private'}, 'revision': 0})).status_code == 409
        assert (await admin.post(PREFIX, headers=headers, json={'draft': {**draft, 'slug': 'karta-zhelaniy-2027'}, 'revision': 0})).status_code == 409
        reply = await admin.post(PREFIX, headers=headers, json={'draft': draft, 'revision': 0})
        assert reply.status_code == 200, reply.text
        identifier = reply.json()['id']
        assert not await store.snapshot()
        await admin.post(PREFIX + '/publish', headers=headers, json={'id': identifier, 'revision': 1, 'action': 'publish'})
        [public] = await store.snapshot()
        assert public['title'] == draft['title'] and 'id' not in public
        assert (await admin.post(PREFIX, headers=headers, json={'id': identifier, 'draft': draft, 'revision': 1})).status_code == 409
        assert (await admin.post(PREFIX, headers=headers,
                                 json={'id': identifier, 'draft': {**draft, 'slug': 'another-guide'}, 'revision': 2})).status_code == 409
        edited = {**draft, 'title': 'Приватная следующая редакция'}
        assert (await admin.post(PREFIX, headers=headers, json={'id': identifier, 'draft': edited, 'revision': 2})).status_code == 200
        assert await store.snapshot() == [public]
        assert (await admin.post(PREFIX + '/publish', headers=headers,
                                 json={'id': identifier, 'revision': 3, 'action': 'unpublish'})).status_code == 200
        assert await store.snapshot() == []
        listing = await admin.get(PREFIX)
        assert listing.headers['x-robots-tag'] == 'noindex, nofollow'
        assert listing.json()['articles'][0]['draft'] == edited
