"""Durable admin-only worker. GET retries are safe; unknown paid POSTs are manual."""
from safe_logging import get_logger
from private_media import download_button
from private_media import job_scope
import asyncio
import json
import logging
import time

from . import repository as repo
from .adapters import TemporaryPollError, KlingTaskFailed
from .render import Renderer
from .diagnostics import log_preflight_failure
from .prompts import validate_scene_image_references
from .tts import validate_speech_snapshot
from . import rules

logger = get_logger(__name__)


class Worker:
    def __init__(self, bot, admin_id, settings, providers, assets):
        self.bot, self.admin_id, self.settings = bot, admin_id, settings
        self.providers, self.assets = providers, assets
        self.renderer = Renderer(assets)
        self._notice_lock = asyncio.Lock()
        # Reuse the same MAX token while its video is processing / delivery retries.
        # This cache never contains provider tasks and cannot resubmit a paid job.
        self._media_uploads = {}

    async def heartbeat(self, key):
        while True:
            await asyncio.sleep(30)
            await repo.update_job(key, lease_until=int(time.time())+120)

    async def save_result(self, job, snap, *, data=None, url=None, suffix='png', metadata=None):
        asset_id = await self.assets.retain(snap, job['kind'], data=data, url=url, suffix=suffix, job_id=job['id'])
        if metadata is not None:
            async with repo.connect() as db:
                await db.execute('UPDATE cartoon_assets SET metadata=? WHERE id=?',(repo.encoded(metadata),asset_id))
                await db.commit()
        await repo.update_job(job['id'],status='publishing')
        await self.publish_result(job)

    @job_scope('studio')
    async def publish_result(self, job):
        _,result_url=await self.assets.result_for_job(job)
        current = await repo.job(job['id'])
        await repo.update_job(job['id'], status='done', actual=0 if job['kind']=='assemble' else current['actual'],
                              result_url=result_url,lease_until=0,error=None,notified=0)
        logger.info('Результат сохранён: %s',result_url)
        await self.notices()

    @job_scope('studio')
    async def execute(self, item):
        key, kind = item['id'], item['kind']
        snap = json.loads(item['snapshot'])
        snap['job_id'] = key
        preflight = item['status']=='preparing'
        beat = asyncio.create_task(self.heartbeat(key))
        try:
            if item['status']=='publishing':
                await self.publish_result(item)
                return
            strict = rules.strict(snap['spec']) if item['target']=='scene' else False
            video_provider=snap.get('quote',{}).get('video_provider',snap['spec'].get('video_provider'))
            heygen = kind=='video' and video_provider=='heygen'
            silent_heygen = kind=='video' and video_provider=='heygen_video'
            kling_avatar = kind=='video' and video_provider=='kling_avatar'
            if strict:
                rules.validate(snap['spec'])
                from .episode_four_media import validate as validate_four
                validate_four(snap,kind)
            if heygen and item['status']=='avatar_polling':
                result=await self.providers.studio_heygen.poll(item['provider_id'],avatar=True)
                if result is None:
                    await repo.update_job(key,lease_until=0,next_attempt=int(time.time())+15)
                else:
                    await repo.update_job(key,status='video_preparing',lease_until=0,next_attempt=0)
                return
            if heygen and item['status']=='video_preparing':
                await self.validate_scene_audio(snap)
                speech_url=await self.assets.asset_url(snap['assets']['speech'])
                if not await repo.begin_submission(key): return
                preflight=False
                task=await self.providers.studio_heygen.avatar_video(item['provider_id'],speech_url,key+'-video')
                await asyncio.shield(repo.update_job(key,status='polling',provider_id=task,usage=repo.encoded({'provider':'heygen','stage':'video','input_type':'avatar'}),lease_until=0,next_attempt=int(time.time())+15))
                return
            if kind == 'video' and item['status'] == 'polling':
                result = dict(url=item['result_url']) if item['result_url'] else await (
                    self.providers.studio_heygen.poll(item['provider_id']) if heygen else
                    self.providers.studio_heygen.poll_silent(item['provider_id']) if silent_heygen else self.providers.kling.poll(item['provider_id']))
                if result is None:
                    await repo.update_job(key, lease_until=0, next_attempt=int(time.time())+15)
                    return
                await repo.update_job(key, result_url=result['url'], usage=repo.encoded(result.get('usage', {})))
                if strict:
                    relative,_=await self.assets.download(result['url'],'mp4',job_id=key,name='provider-video.mp4')
                    await self.assets.retain(snap,'video_source',data=self.assets.path(relative).read_bytes(),suffix='mp4',job_id=key)
                    path=await self.renderer.normalize_video(snap,self.assets.path(relative))
                    await self.save_result(item,snap,data=path.read_bytes(),suffix='mp4',metadata={'duration_seconds':5,'production_rules':rules.VERSION,'image_id':snap['assets']['image']['id'],'speech_id':snap['assets'].get('speech',{}).get('id'),**snap.get('normalization_metadata',{})})
                    await repo.scene_validation(snap,'video_ready')
                else:
                    await self.save_result(item,snap,url=result['url'],suffix='mp4')
                return
            if kind == 'assemble':
                path = await self.renderer.assemble(snap)
                await self.save_result(item,snap,data=path.read_bytes(),suffix='mp4')
                return
            if kind=='video' and snap['spec'].get('local_dream_video'):
                from .episode_four_media import clip
                path=await clip(self.renderer,snap)
                await self.save_result(item,snap,data=path.read_bytes(),suffix='mp4',metadata={'duration_seconds':5,'production_rules':rules.VERSION,'image_id':snap['assets']['image']['id'],'speech_id':None,'provider':'local'})
                return
            if heygen or silent_heygen: self.providers.studio_heygen.ready()
            if not (kind=='image' and snap['spec'].get('local_dream_image')):
                self.providers.preflight('heygen_video' if heygen or silent_heygen else kind)
            if strict and kind=='video': self.renderer.ready()
            if strict and kind=='video': await self.validate_scene_audio(snap)
            if kind == 'image':
                validate_scene_image_references(snap)
            if kind == 'speech':
                validate_speech_snapshot(snap)
            # Persist exact approved inputs before the paid request.
            await self.assets.retain(snap,'job_source',data=repo.encoded(snap).encode(),suffix='json',job_id=key)
            image_url = speech_url = None
            if kind == 'video':
                image_url = await self.assets.asset_url(snap['assets']['image'])
                if heygen or kling_avatar:
                    speech_url = await self.assets.asset_url(snap['assets']['speech'])
            if not await repo.begin_submission(key):
                return
            preflight = False
            if kind == 'image':
                data = await self.providers.image(snap)
                await self.save_result(item,snap,data=data)
            elif kind=='video' and kling_avatar:
                task=await self.providers.kling.avatar(image_url,speech_url,
                    snap['spec'].get('motion','')+' Preserve the approved cartoon character, framing and apartment. '
                    'Speak only the supplied audio; no extra speech, subtitles or other characters.')
                await asyncio.shield(repo.update_job(key,status='polling',provider_id=task,
                    usage=repo.encoded({'provider':'kling_avatar','stage':'video','input_type':'image_and_approved_audio'}),
                    lease_until=0,next_attempt=int(time.time())+15))
            elif kind == 'video' and silent_heygen:
                task=await self.providers.studio_heygen.silent_video(image_url,snap['spec'],key+'-video')
                await asyncio.shield(repo.update_job(key,status='polling',provider_id=task,usage=repo.encoded({'provider':'heygen_video','stage':'video','input_type':'image_to_video'}),lease_until=0,next_attempt=int(time.time())+15))
            elif kind == 'video' and heygen:
                task=await self.providers.studio_heygen.scene_video(image_url,speech_url,key+'-video')
                await asyncio.shield(repo.update_job(key,status='polling',provider_id=task,usage=repo.encoded({'provider':'heygen','stage':'video','input_type':'image'}),lease_until=0,next_attempt=int(time.time())+15))
            elif kind == 'video':
                task = await self.providers.kling.submit(image_url, repo.encoded(snap['spec']) +
                    f" Complete the main action within {snap['spec']['duration']} seconds, then hold naturally. "
                    'Preserve all reference identities and apartment. No subtitles, advertising or audio.', snap['quote']['duration'])
                await asyncio.shield(repo.update_job(key,status='polling',provider_id=task,lease_until=0,
                                                    next_attempt=int(time.time())+15))
            elif kind == 'speech':
                paths = []
                for line in snap['spec']['dialogue']:
                    data = await self.providers.speech_line(snap,line)
                    relative, checksum = await self.assets.write(data,'mp3',job_id=key,name=f'speech-line-{len(paths)+1}.mp3')
                    measured = {}
                    if strict or snap['spec'].get('speech_speeds'):
                        from .render import duration
                        measured['duration_seconds'] = await duration(self.assets.path(relative))
                    await repo.add_asset(snap['project_id'],snap['target'],snap['id'],'speech_line',
                        snap['context_hash'],relative,checksum,job_id=key,metadata=repo.encoded(dict(line,**measured)))
                    paths.append(self.assets.path(relative))
                result = await self.renderer.speech(paths)
                if strict:
                    from .render import duration
                    seconds=await duration(result)
                    profile=snap['quote']['speech_profiles'][snap['spec']['speaker_id']]
                    try:
                        rules.audio_seconds(seconds)
                    except ValueError as exc:
                        await self.assets.retain(snap,'speech_rejected',data=result.read_bytes(),suffix='mp3',job_id=key)
                        message=str(exc)+' Предложение: '+rules.shorter_suggestion(snap['spec']['dialogue'][0]['text'])
                        await repo.scene_validation(snap,'audio_too_long',seconds=seconds,error=message,profile=profile)
                        raise ValueError(message) from None
                    await self.save_result(item,snap,data=result.read_bytes(),suffix='mp3',metadata=rules.speech_metadata(snap,seconds))
                    await repo.scene_validation(snap,'audio_ready',seconds=seconds,profile=profile)
                else:
                    await self.save_result(item,snap,data=result.read_bytes(),suffix='mp3')
        except asyncio.CancelledError:
            # Keep submitting + lease as durable evidence; recovery never resubmits it.
            raise
        except Exception as exc:
            # Diagnose before persistence: even a subsequent SQLite error must not hide the original stack.
            if preflight:
                log_preflight_failure(logger,key,exc,self.settings,self.providers)
            current = await repo.job(key)
            attempts = current['attempts']+1
            polling = current['status'] in ('polling','avatar_polling') and current['provider_id']
            if current['status']=='publishing' and attempts < 5:
                await repo.update_job(key,status='publishing',attempts=attempts,lease_until=0,
                    next_attempt=int(time.time())+min(300,15*2**attempts),error='temporary_publication_failure')
            elif polling and attempts < 5 and (isinstance(exc, TemporaryPollError) or current['result_url']):
                await repo.update_job(key,status=current['status'],attempts=attempts,lease_until=0,
                    next_attempt=int(time.time())+min(300,15*2**attempts),error='temporary_poll_or_download')
            else:
                state = ('failed' if isinstance(exc,KlingTaskFailed) else
                         'preflight_failed' if current['status']=='preparing' else 'manual')
                await repo.update_job(key,status=state,error=str(exc)[:1500] if rules.strict(snap['spec']) and isinstance(exc,ValueError) else type(exc).__name__,lease_until=0,notified=0)
            # Do not log exception contents: provider errors may contain credentials/personal text.
            if not preflight:
                logger.warning('Мультстудия: задание %s требует проверки (%s).',key,type(exc).__name__)
        finally:
            beat.cancel()
            try:
                await beat
            except asyncio.CancelledError:
                pass

    async def validate_scene_audio(self, snap):
        from .heygen_subjects import validate as validate_subjects
        if snap['spec'].get('video_provider')=='heygen': validate_subjects(snap)
        rules.validate_audio_asset(snap)
        if snap['spec'].get('dialogue'):
            from .episode_two import speech_profiles
            if await speech_profiles(snap)!=snap['quote']['speech_profiles']:
                raise ValueError('Голос или скорость изменились после подтверждения. Видео не отправлено.')
            from .render import duration
            voice=snap['assets']['speech']
            seconds=await duration(self.assets.path(voice['path']))
            rules.audio_seconds(seconds)
            recorded=json.loads(voice['metadata'])['audio_duration_seconds']
            if abs(seconds-recorded)>0.05:
                raise ValueError('Длительность файла не совпадает с сохранённой проверкой озвучки.')

    async def notices(self):
        if not callable(getattr(self.bot,'send_message',None)):
            return
        async with self._notice_lock:
            await self._notices()

    async def _notices(self):
        async with repo.connect() as db:
            items = await repo.rows(db, "SELECT * FROM cartoon_jobs WHERE status IN ('done','manual','failed','preflight_failed') AND notified=0 LIMIT 10")
        from max_subject_requests import permits

        for item in items:
            async with repo.connect() as db:
                project = await repo.one(db, 'SELECT owner_id FROM cartoon_projects WHERE id=?', (item['project_id'],))
            if project is None or not await permits(project['owner_id'], operation='multstudio:' + item['id']):
                continue
            text = f"Мультстудия: {item['kind']}, задание {item['id']}, статус {item['status']}. "
            if item.get('error') and rules.VERSION in item['snapshot']:
                text += item['error']+' '
            text += 'Откройте /multstudio → проект → Сцены → Задания.'
            try:
                if item['status']=='done' and repo.is_media_job(item):
                    _,url=await self.assets.result_for_job(item)
                    sent=await self.send_result_to_admin(item['id'],item['kind'],url)
                else:
                    sent=await self.bot.send_message(user_id=self.admin_id,text=text)
                if sent is not None:
                    await repo.update_job(item['id'],notified=1)
                    self._media_uploads.pop(item['id'],None)
                    logger.info('Мультстудия: результат доставлен job=%s kind=%s',item['id'],item['kind'])
            except Exception as exc:
                logger.warning('Мультстудия: не доставлено уведомление job=%s kind=%s error=%s; повторится только доставка.',
                               item['id'],item['kind'],type(exc).__name__)

    @job_scope('studio')
    async def send_result_to_admin(self, job_id, kind, public_url):
        """Send a retained result only; never enter generation or billing paths."""
        from maxapi.types import CallbackButton, LinkButton
        from maxapi.utils.inline_keyboard import InlineKeyboardBuilder
        item=await repo.job(job_id)
        asset=await repo.job_result(job_id)
        if not item or item['status']!='done' or item['kind']!=kind or not asset:
            raise ValueError('Готовый результат задания не найден.')
        media=self._media_uploads.get(job_id)
        image=repo.is_image_job(item)
        if media is None:
            if image:
                from image_service import upload_image_for_max
                media=await upload_image_for_max(self.bot,public_url)
            elif kind=='speech':
                from media_service import upload_audio_for_max
                media=await upload_audio_for_max(self.bot,public_url)
            elif kind in ('video','assemble','episode_assembly'):
                from media_service import upload_video_for_max
                media=await upload_video_for_max(self.bot,public_url)
            else:
                raise ValueError('Для этого типа задания нет медиа-доставки.')
            expected='image' if image else 'audio' if kind=='speech' else 'video'
            if getattr(media.type,'value',media.type)!=expected:
                raise ValueError('MAX вернул вложение неверного типа.')
            self._media_uploads[job_id]=media
        from result_navigation import result_keyboard
        attachments=[media]
        keyboard=InlineKeyboardBuilder()
        if image:
            character=item['target']=='character'
            text='✅ Эталон сгенерирован!' if character else '✅ Изображение сцены сгенерировано!'
            approve='studio:approve_reference:'+job_id if character else 'studio:approve:'+asset['id']
            keyboard=InlineKeyboardBuilder().row(CallbackButton(text='✅ Утвердить',payload=approve)).row(
                CallbackButton(text='🔄 Перегенерировать',payload=f"studio:make:image:{item['target']}:{item['target_id']}"))
        elif kind=='video':
            snap=json.loads(item['snapshot'])
            number=snap['spec'].get('display_number',snap.get('number'))
            if number is None:
                scene=await repo.get('scene',item['target_id'])
                number=scene['number'] if scene else '?'
            text=f'🎬 Сцена {number} оживлена! Посмотрите результат.'
            keyboard=InlineKeyboardBuilder().row(CallbackButton(
                text='✅ Утвердить',payload='studio:approve_video:'+asset['id'])).row(CallbackButton(
                text='🔄 Перегенерировать',payload='studio:make:video:scene:'+item['target_id']))
        elif kind=='speech':
            text='🎧 Озвучка готова'
        else:
            text='🎉 Мультфильм собран! Скачайте или отправьте в соцсети.'
            keyboard.row(download_button(text='📥 Скачать MP4',url=public_url))
        attachments.append(result_keyboard(keyboard))
        sent = await self.bot.send_message(user_id=self.admin_id, text=text, attachments=attachments)
        from media_retention import observe_delivery

        await observe_delivery("multstudio", job_id, self.admin_id, sent, media,
                               outputs=(public_url, 'studio-local:' + asset['path']))
        return sent

    async def lane(self):
        while True:
            try:
                item = await repo.claim()
                if item:
                    await self.execute(item)
                else:
                    await asyncio.sleep(3)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning('Мультстудия: временная ошибка очереди.')
                await asyncio.sleep(5)

    async def run(self):
        if not self.admin_id or not self.settings.enabled:
            return
        lanes = [asyncio.create_task(self.lane()) for _ in range(self.settings.concurrency)]
        try:
            while True:
                await self.notices()
                await asyncio.sleep(5)
        finally:
            for task in lanes:
                task.cancel()
            await asyncio.gather(*lanes, return_exceptions=True)
