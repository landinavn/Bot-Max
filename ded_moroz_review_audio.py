"""Attach an already synthesized, verified preview to a paid duration-held order."""

import argparse
import asyncio
import json
import os
import stat
import sys
from contextlib import nullcontext
from pathlib import Path

import aiosqlite

import database
import ded_moroz_family as family
import ded_moroz_sales as sales
from commercial_recovery import product_scope
from config import Config
from ded_moroz import Settings
from heygen_tts import HeyGenSpeechError, HeyGenTTSAdapter, prepare_speech_text
from media_lifecycle_runtime import operation_fence
from media_service import audio_duration
from multstudio.assets import Assets
from private_media import Access, Owner, media_scope


async def review(assets, settings, stage, key, user_id, text, *, apply=False):
    text = prepare_speech_text(text)
    if not text or len(text) > 10000:
        raise ValueError('Укажите утверждённый текст подготовленной озвучки.')
    info = stage.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('Каталог проверки должен принадлежать оператору и иметь права 0700.')

    db_uri = Path(database.DATABASE_PATH).absolute().as_uri() + ('?mode=rw' if apply else '?mode=ro')
    async with operation_fence() if apply else nullcontext():
        async with aiosqlite.connect(db_uri, uri=True, timeout=30) as db:
            db.row_factory = aiosqlite.Row
            await db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
            async with db.execute('''SELECT o.*, p.variant AS paid_variant, p.children_count AS paid_count,
                a.voice_id, a.model FROM ded_moroz_orders o
                JOIN ded_moroz_payments p ON p.order_id=o.payment_order_id AND p.status='paid'
                    AND p.claimed_id=o.id AND p.user_id=o.user_id
                JOIN ded_moroz_audio_versions a ON a.order_id=o.id AND a.version=o.version
                WHERE o.id=? AND o.user_id=? AND o.status='manual' AND o.error='audio_ready:duration_limit'
                    AND o.regeneration_attempts=1 AND a.provider='heygen' AND a.duration>?
                    AND COALESCE(o.video_id, '')='' AND o.video_url IS NULL AND o.raw_path IS NULL
                    AND o.output_path IS NULL AND o.output_url IS NULL
                    AND o.approved_audio_path IS NULL AND o.approved_audio_url IS NULL''',
                (key, user_id, sales.MAX_SPEECH_SECONDS)) as cursor:
                order = await cursor.fetchone()
            if order is None:
                raise ValueError('Заказ не находится на удержании по длительности или не прошёл контроль оплаты.')
            is_family = family.is_family(order['details'])
            expected_variant = 'family' if is_family else 'single'
            if order['paid_variant'] != expected_variant or (is_family and order['paid_count'] != family.count(json.loads(order['details']))):
                raise ValueError('Оплаченный вариант не совпадает с параметрами заказа.')

            version = order['version'] + 1
            async with db.execute('SELECT MAX(version), MIN(duration) FROM ded_moroz_audio_versions WHERE order_id=?', (key,)) as cursor:
                last, shortest = await cursor.fetchone()
            if last != order['version'] or shortest is None or shortest <= sales.MAX_SPEECH_SECONDS:
                raise ValueError('У заказа уже есть другой вариант, который требует проверки.')

            review_assets = Assets(stage, assets.config)
            adapter = HeyGenTTSAdapter(None, order['voice_id'], review_assets, model=order['model'],
                speed=settings.speech_speed, pitch_semitones=settings.pitch_semitones,
                echo_delay_ms=settings.echo_delay_ms, echo_decay=settings.echo_decay)
            relative = await adapter.cached_speech(text, job_id=key, version=version)
            if relative is None:
                raise ValueError('Не найдено подтверждение подготовленной озвучки.')
            source = review_assets.path(relative)
            reviewed = stage / 'review.mp3'
            if not stat.S_ISREG(reviewed.lstat().st_mode) or not reviewed.samefile(source):
                raise ValueError('Подготовленный MP3 не совпадает с файлом прослушивания.')
            seconds = await audio_duration(source)
            if not 0 < seconds <= sales.MAX_SPEECH_SECONDS:
                raise ValueError(f'Длительность {seconds:.2f} с выходит за предел {sales.MAX_SPEECH_SECONDS:g} с.')
            if not apply:
                return seconds

            data = await asyncio.to_thread(source.read_bytes)
            with product_scope('ded_moroz'), media_scope(Access(Owner('max', str(user_id)), 'service', 'ded_moroz:' + key)):
                path, _ = await assets.write(data, 'mp3', job_id=key, name='review-v'+str(version)+'.mp3')
            await db.execute('''INSERT INTO ded_moroz_audio_versions
                (order_id,version,text,voice_id,provider_url,path,provider,submitted_text,model,request_sha256,details,duration)
                VALUES (?,?,?,?,'',?,'heygen',?,?,?,?,?)''',
                (key, version, text, order['voice_id'], path, text, order['model'], adapter.fingerprint(text), order['details'], seconds))
            await db.execute('''UPDATE ded_moroz_orders SET text=?, version=?, audio_path=?, audio_url=NULL,
                speech_provider_url=NULL, status='audio_publish', error=NULL, next_attempt=0,
                preview_sent=0, preview_mid=NULL, preview_version=NULL WHERE id=?''', (text, version, path, key))
            await db.commit()
            return seconds


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--order', required=True)
    parser.add_argument('--user-id', type=int, required=True)
    parser.add_argument('--stage', type=Path, required=True)
    parser.add_argument('--apply', action='store_true', help='Поставить MP3 в очередь отправки клиенту на согласование')
    args = parser.parse_args()
    os.umask(0o077)
    try:
        config = Config.from_env()
        settings = Settings.from_config(config)
        seconds = asyncio.run(review(Assets(settings.root, config), settings, args.stage, args.order,
            args.user_id, sys.stdin.read(10001), apply=args.apply))
    except (ValueError, HeyGenSpeechError) as error:
        parser.exit(1, str(error) + '\n')
    except (OSError, RuntimeError, aiosqlite.Error) as error:
        parser.exit(1, f'Проверка остановилась ({type(error).__name__}).\n')
    message = 'MP3 поставлен в очередь согласования' if args.apply else 'Проверка пройдена, заказ без изменений'
    print(f'{message}. Озвучка {seconds:.2f} с из {sales.MAX_SPEECH_SECONDS:g} с.')


if __name__ == '__main__':
    main()
