"""Private article drafts and an explicit, read-only export for the static build."""

import argparse
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
import stat
from uuid import uuid4
from zoneinfo import ZoneInfo

from accounts.storage import connect, transaction

ROOT = Path(__file__).resolve().parents[1]
PRODUCTS = ('/postcards', '/vision-board', '/photosessions', '/musical-postcards', '/songs',
            '/animation', '/cartoons', '/ded-moroz', '/multstudio', '/custom-order')
MAX_ARTICLES = 200
APPLICATION_ID = 0x57415231
SCHEMA = """CREATE TABLE articles (
    id TEXT PRIMARY KEY NOT NULL, slug TEXT UNIQUE NOT NULL, revision INTEGER NOT NULL,
    draft TEXT NOT NULL, published TEXT, first_published TEXT, modified INTEGER NOT NULL,
    editor TEXT NOT NULL
) STRICT"""


class ArticleConflict(ValueError):
    pass


def private_path(path):
    if (not path.is_absolute() or path != path.resolve()
            or any(path.is_relative_to(base) for base in (ROOT, Path('/var/www'), Path('/srv/www')))):
        raise ValueError('Store articles in a private directory outside the site and checkout')
    directory = path.parent.stat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid() or directory.st_mode & 0o077:
        raise ValueError('The private article directory must belong to the service user')
    return path


def initialize(path):
    private_path(path)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    with sqlite3.connect(path) as database:
        database.execute(f'PRAGMA application_id={APPLICATION_ID}')
        database.execute(SCHEMA)


class ArticleStore:
    def __init__(self, path):
        self.path = private_path(path)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or info.st_mode & 0o077):
            raise ValueError('Unsafe article database')
        with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
            if db.execute('PRAGMA application_id').fetchone() != (APPLICATION_ID,):
                raise ValueError('Expected the dedicated article database')
        sources = json.loads((ROOT / 'web/media/manifest.json').read_text())
        self.covers = frozenset(row['file'] for row in sources if row['kind'] in ('image', 'poster', 'brand'))
        self.seed_slugs = frozenset(row['slug'] for row in json.loads((ROOT / 'web/content/articles.json').read_text()))

    async def items(self):
        async with connect(self.path, 2, readonly=True) as db:
            async with db.execute('SELECT id, revision, draft, published IS NOT NULL AS live, first_published FROM articles ORDER BY modified DESC,id') as cursor:
                return [{**dict(row), 'draft': json.loads(row['draft']), 'live': bool(row['live'])}
                        for row in await cursor.fetchall()]

    async def save(self, identifier, expected, draft, editor, now):
        if (draft['slug'] in self.seed_slugs or draft['cover'] not in self.covers
                or len(set(draft['products'])) != len(draft['products'])
                or any(link not in PRODUCTS for link in draft['products'])):
            raise ArticleConflict('Unavailable slug, cover or service')
        payload = json.dumps(draft, ensure_ascii=False, separators=(',', ':'))
        async with connect(self.path, 2) as db, transaction(db):
            old = await self._find(db, identifier) if identifier else None
            if (identifier is None and expected != 0
                    or identifier is not None and (old is None or old['revision'] != expected)
                    or old and old['first_published'] and old['slug'] != draft['slug']):
                raise ArticleConflict('The revision or the published URL changed')
            duplicate = await db.execute_fetchall('SELECT id FROM articles WHERE slug=? AND id IS NOT ?', (draft['slug'], identifier))
            if duplicate:
                raise ArticleConflict('Article URL is already reserved')
            if old:
                await db.execute('UPDATE articles SET draft=?,slug=?,revision=revision+1,modified=?,editor=? WHERE id=?',
                                 (payload, draft['slug'], now, editor, identifier))
            else:
                [(count,)] = await db.execute_fetchall('SELECT COUNT(*) FROM articles')
                if count >= MAX_ARTICLES:
                    raise ArticleConflict('Article catalog is full')
                identifier = str(uuid4())
                await db.execute('INSERT INTO articles VALUES (?,?,1,?,NULL,NULL,?,?)',
                                 (identifier, draft['slug'], payload, now, editor))
        return identifier

    async def publish(self, identifier, expected, action, editor, now):
        async with connect(self.path, 2) as db, transaction(db):
            old = await self._find(db, identifier)
            if old is None or old['revision'] != expected:
                raise ArticleConflict('Article revision changed')
            published, first = None, old['first_published']
            if action == 'publish':
                first = first or datetime.fromtimestamp(now, ZoneInfo('Europe/Moscow')).date().isoformat()
                published = json.dumps({**json.loads(old['draft']), 'published': first}, ensure_ascii=False, separators=(',', ':'))
            await db.execute('UPDATE articles SET published=?,first_published=?,revision=revision+1,modified=?,editor=? WHERE id=?',
                             (published, first, now, editor, identifier))

    @staticmethod
    async def _find(db, identifier):
        async with db.execute('SELECT * FROM articles WHERE id=?', (identifier,)) as cursor:
            return await cursor.fetchone()

    async def snapshot(self):
        async with connect(self.path, 2, readonly=True) as db:
            async with db.execute('SELECT published FROM articles WHERE published IS NOT NULL ORDER BY slug') as cursor:
                return [json.loads(row[0]) for row in await cursor.fetchall()]


def main():
    parser = argparse.ArgumentParser(description='Manage the private storefront article store')
    parser.add_argument('action', choices=('init', 'export'))
    parser.add_argument('database', type=Path)
    args = parser.parse_args()
    if args.action == 'init':
        initialize(args.database)
    else:
        print(json.dumps(asyncio.run(ArticleStore(args.database).snapshot()), ensure_ascii=False))


if __name__ == '__main__':
    main()
