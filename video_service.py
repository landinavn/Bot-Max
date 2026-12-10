"""Генерация видео PiAPI/Kling: повторы внутренних ошибок и ограниченное ожидание."""
from safe_logging import get_logger

import asyncio
import json
import logging
from time import monotonic
from collections.abc import Awaitable, Callable
from urllib.parse import quote, urlsplit

import httpx

from config import Config
from image_service import count_people_in_photo

logger = get_logger(__name__)
TASK_URL = "https://api.piapi.ai/api/v1/task"
POLL_INTERVAL = 15
REQUEST_TIMEOUT = 30
DEFAULT_ANIMATION_PROMPT = "The character is smiling, blinking naturally, and slightly moving their head from side to side."
CARTOON_ANIMATION_PROMPT = (DEFAULT_ANIMATION_PROMPT +
    ' The character makes small, natural hand gestures and subtle upper-body movements. '
    'Keep hands anatomically correct; no exaggerated gestures.')
PHOTO_ANIMATION_PROMPT = (
    'Bring this real photograph gently to life. Preserve the exact identities, ages, clothing, and background. '
    'If people are present, add warm smiles. Each person may blink naturally at most ONCE during the entire 5-second video. '
    'Make it one brief, gentle closure and reopening of both eyes, then keep the eyes naturally open for the rest of the video. '
    'No repeated blinking, eyelid fluttering, or winking. In group photos, do not synchronize the blinks. '
    'If a person has a hand already visible in the photo, let them give a small, slow wave with ONLY ONE existing visible hand. '
    'Keep their other hand and body still. If no hand is visible, animate only smiling and the single brief blink described above; do not introduce a hand. '
    'Preserve the original number of arms and hands and their anatomy. No extra, duplicated or newly appearing hands, arms or fingers. '
    'Keep the camera steady. '
    'Photorealistic, no cartoon transformation, no new people, no distorted faces or extra limbs.'
)


CARTOON_VIDEO_PROMPTS = {
    'theme_ny': CARTOON_ANIMATION_PROMPT + ' Snow is falling, fairy lights are twinkling.',
    'theme_bday': CARTOON_ANIMATION_PROMPT + ' Balloons are floating, confetti is falling.',
    'theme_bday_kid': CARTOON_ANIMATION_PROMPT + ' Pastel balloons are bobbing, confetti is floating.',
    'theme_valentine': CARTOON_ANIMATION_PROMPT + ' Hearts are pulsing, rose petals are falling.',
    'theme_feb23': CARTOON_ANIMATION_PROMPT + ' The St. George ribbon is waving, snow is falling.',
    'theme_mar8': CARTOON_ANIMATION_PROMPT + ' Flowers are swaying, sunlight is shimmering.',
    'theme_mother': CARTOON_ANIMATION_PROMPT + ' Soft particles are floating.',
    'theme_mother_bday': CARTOON_ANIMATION_PROMPT + ' Warm festive birthday lights.',
    'theme_father': CARTOON_ANIMATION_PROMPT + ' Warm light is flickering, dust motes are floating.',
}


CROWD_VIDEO_PROMPT = (
    'Cinematic background animation only. The glowing lights shimmer, and there is a subtle camera zoom. '
    'The people remain completely still like in a photograph. DO NOT animate faces or bodies.'
)


def build_video_prompt(mode: str, people_count: int = 0) -> str:
    """Добавить только подходящие стилю эффекты; неизвестный стиль получает нейтральную анимацию."""
    if people_count > 5:
        return CROWD_VIDEO_PROMPT
    normalized = (mode or '').lower()
    if normalized in CARTOON_VIDEO_PROMPTS:
        return CARTOON_VIDEO_PROMPTS[normalized]
    prompt = DEFAULT_ANIMATION_PROMPT
    scrapbook = 'scrapbook' in normalized or 'modern_card' in normalized
    winter_scrapbook = scrapbook and any(season in normalized for season in ('winter', 'christmas', 'snow'))
    if 'ny' in normalized or winter_scrapbook:
        prompt += ' Snow is gently falling in the background.'
    if 'bday' in normalized:
        prompt += ' If there is a birthday cake, the candles are flickering gently.'
    if normalized == 'mode_goodmorning':
        prompt += ' If there is a coffee cup, warm steam is rising from it.'
    return prompt


class VideoServiceError(RuntimeError):
    """Ошибка PiAPI с кодом провайдера или HTTP для точного выбора повторов."""

    def __init__(self, message: str, *, code=None, http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.http_status = http_status


class VideoTaskFailed(VideoServiceError):
    """PiAPI explicitly marked an accepted task as failed; polling cannot repair it."""


def _api_key() -> str:
    key = Config.from_env().piapi_key
    if not key:
        raise VideoServiceError("Задайте PIAPI_KEY для генерации видео.")
    return key


def _safe_detail(value, key: str) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text.replace(key, "[REDACTED]")[:2000]


def _is_https_url(value) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme == "https" and bool(parsed.hostname) and not (parsed.username or parsed.password)
    except ValueError:
        return False


async def _request(client, method: str, url: str, key: str, *, redact=False, **kwargs) -> dict:
    try:
        response = await client.request(method, url, headers={"X-API-Key": key}, **kwargs)
    except httpx.TimeoutException:
        raise VideoServiceError("Таймаут HTTP-запроса PiAPI.") from None
    except httpx.RequestError:
        raise VideoServiceError("Не удалось подключиться к PiAPI.") from None
    from commercial_recovery import active
    if not response.is_success:
        detail = '' if redact or active() else ': ' + _safe_detail(response.text, key)
        raise VideoServiceError(f"PiAPI HTTP {response.status_code}{detail}", http_status=response.status_code)
    try:
        result = response.json()
    except ValueError:
        raise VideoServiceError("PiAPI вернул некорректный JSON.") from None
    if not isinstance(result, dict):
        raise VideoServiceError("PiAPI вернул некорректный объект ответа.")
    if result.get("code") not in (None, 200):
        detail = '' if redact or active() else ': ' + _safe_detail(result, key)
        raise VideoServiceError(f"Ошибка PiAPI{detail}", code=result.get("code"))
    return result


def _kling_payload(image_url, prompt):
    if not _is_https_url(image_url):
        raise ValueError("Для PiAPI нужна HTTPS-ссылка на изображение.")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("Промпт видео не должен быть пустым.")
    return {
        "model": "kling", "task_type": "video_generation",
        "input": {"image_url": image_url, "prompt": prompt, "version": "3.0", "mode": "std", "duration": 5,
                  "enable_audio": False},
        "config": {"service_mode": "public"},
    }


async def _submit_video(client, key, payload, *, redact=False):
    result = await _request(client, "POST", TASK_URL, key, redact=redact, json=payload)
    data = result.get("data")
    task_id = data.get("task_id") if isinstance(data, dict) else None
    if not isinstance(task_id, str) or not task_id.strip():
        raise VideoServiceError("Нет data.task_id в ответе PiAPI.")
    return task_id


async def create_video_task(image_url: str, prompt: str) -> str:
    """Create one paid Kling task through the existing MAX media route."""
    from legacy_media import vendor_input

    image_url = await vendor_input(image_url, 'piapi-kling')
    payload, key = _kling_payload(image_url, prompt), _api_key()
    logger.info("PiAPI: создаю задачу Kling (5 секунд, std, 3.0, enable_audio=false).")
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, trust_env=False) as client:
        task_id = await _submit_video(client, key, payload)
    logger.info("PiAPI: создана задача %s", task_id)
    return task_id


async def poll_video_once(client, key, task, *, redact=False):
    result = await _request(client, "GET", TASK_URL + "/" + quote(task, safe=""), key, redact=redact)
    data = result.get("data")
    if not isinstance(data, dict):
        raise VideoServiceError("Нет data в ответе PiAPI.")
    if data.get("status") == "completed":
        output = data.get("output")
        video = output.get("video") if isinstance(output, dict) else None
        if not _is_https_url(video):
            raise VideoServiceError("Нет HTTPS-ссылки data.output.video в ответе PiAPI.")
        return video
    if data.get("status") == "failed":
        detail = data.get("error") or data.get("message") or "Причина не указана"
        raise VideoTaskFailed("PiAPI: задача завершилась с ошибкой."
                              if redact else f"PiAPI: задача завершилась с ошибкой: {_safe_detail(detail, key)}")
    return None


async def create_video_task_with_retry(image_url: str, prompt: str) -> str:
    """До трёх POST только после явного ответа 10000/500 без принятой задачи."""
    from commercial_recovery import active
    if active():
        return await create_video_task(image_url, prompt)
    for attempt in range(3):
        try:
            return await create_video_task(image_url, prompt)
        except VideoServiceError as exc:
            if exc.code not in (10000, 500, '10000', '500') and exc.http_status != 500:
                raise
            if attempt == 2:
                raise VideoServiceError("Сервис Kling временно недоступен. Попробуйте позже.") from exc
            logger.warning("Попытка %s провалилась (Internal error). Повтор через 15 секунд...", attempt + 1)
            await asyncio.sleep(15)
    raise AssertionError("Недостижимый конец цикла повторов PiAPI.")


async def poll_video_task(task_id: str, timeout: int = 1200) -> str:
    """Опрос каждые 15 секунд, до 20 минут; общий таймаут включает ожидание HTTP."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("Не задан task_id PiAPI.")
    if timeout <= 0:
        raise ValueError("Таймаут PiAPI должен быть положительным.")
    key = _api_key()
    started_at = monotonic()
    logger.info("PiAPI: начинаю ожидание задачи %s (лимит %s секунд)", task_id, timeout)
    try:
        async with asyncio.timeout(timeout):
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT, trust_env=False) as client:
                while True:
                    await asyncio.sleep(POLL_INTERVAL)
                    video = await poll_video_once(client, key, task_id)
                    elapsed = max(0, monotonic() - started_at)
                    remaining = max(0, timeout - elapsed)
                    logger.info("PiAPI: задача %s, прошло %.0f сек, осталось %.0f сек",
                                task_id, elapsed, remaining)
                    if video is not None:
                        return video
    except TimeoutError:
        logger.error("PiAPI: таймаут ожидания задачи %s (%s секунд)", task_id, timeout)
        raise TimeoutError(f"Таймаут ожидания PiAPI ({timeout} секунд), task_id={task_id}") from None


async def generate_video_from_avatar(
    avatar_url: str, prompt: str | None = None, *, mode: str = '', people_count: int | None = None,
    task_id: str | None = None, on_task_created: Callable[[str], Awaitable[None]] | None = None,
) -> str:
    """Создать задачу по аватару и вернуть ссылку на готовое видео."""
    if people_count is None:
        people_count = await count_people_in_photo(avatar_url)
    if not isinstance(people_count, int) or isinstance(people_count, bool) or people_count < 0:
        raise ValueError('Некорректное количество людей на фото.')
    video_prompt = build_video_prompt(mode, people_count) if prompt is None or people_count > 5 else prompt
    logger.info('На фото найдено %s человек. Промпт для Kling: %s', people_count, video_prompt)
    logger.info('Промпт для Kling (%s): %s', mode, video_prompt)
    if task_id is None:
        task_id = await create_video_task_with_retry(avatar_url, video_prompt)
        if on_task_created is not None:
            await on_task_created(task_id)
    return await poll_video_task(task_id)


async def render_ded_moroz(video, child, speech, examples, target, name, *, name_genitive=None):
    """Offline landscape composition; input speech is the exact approved recording."""
    from pathlib import Path
    from media_service import audio_duration
    from multstudio.render import process as render_process
    video,speech,examples,target=map(Path,(video,speech,examples,target))
    child=Path(child) if child is not None else None
    seconds=await audio_duration(speech)
    if not 0<seconds<=1800:raise ValueError('Недопустимая длительность озвучки.')
    for path in (video,speech,examples/'audio/ny_music.mp3',examples/'audio/jingle_bells.mp3',*((child,) if child else ())):
        if not path.is_file():raise ValueError('Не найден файл монтажа: '+path.name)
    target.parent.mkdir(parents=True,exist_ok=True)
    from ded_moroz_frame import create_child_frame, FRAME_PAD
    frame_path=target.with_name(target.stem+'-frame.png')
    if child:photo_width,photo_height=await asyncio.to_thread(create_child_frame,child,frame_path)
    from ded_moroz_intro import create_intro, INTRO_SECONDS
    intro_path=target.with_name(target.stem+'-intro.png')
    await asyncio.to_thread(create_intro,name,intro_path,name_genitive=name_genitive)
    total_seconds=seconds+INTRO_SECONDS
    temporary=target.with_name('rendering.mp4')
    child_index,speech_index,bg_index,jingle_index=1,2,3,4
    if not child:speech_index,bg_index,jingle_index=1,2,3
    intro_index=6 if child else 4
    filters=(
        f'[0:v]setpts=PTS-STARTPTS,scale=1920:1080:force_original_aspect_ratio=increase,'
        f'crop=1920:1080,setsar=1,fps=30,tpad=stop_mode=clone:stop_duration={seconds:.6f},trim=duration={seconds:.6f}[lit];'
        + (f'[{child_index}:v]scale={photo_width}:{photo_height}:flags=lanczos,setsar=1,format=rgba,'
        f'pad=iw+{2*FRAME_PAD}:ih+{2*FRAME_PAD}:{FRAME_PAD}:{FRAME_PAD}:color=black@0[photo];'
        '[5:v]format=rgba[border];'
        '[photo][border]overlay=0:0:format=auto:shortest=1,'
        "drawbox=x=12:y=ih/2:w=3:h=3:color=white@0.9:t=fill:enable='lt(mod(t,1.6),0.18)',"
        "drawbox=x=iw/2:y=12:w=3:h=3:color=white@0.9:t=fill:enable='lt(mod(t+0.7,1.9),0.18)'[pip];"
        f"[lit][pip]overlay=x=W-w-48:y=H-h-48:enable='between(t,{seconds*.3:.6f},{seconds*.7:.6f})':shortest=1[framed];"
        '[framed]format=yuv420p[body];' if child else '[lit]format=yuv420p[body];')
        + f'[{intro_index}:v]setpts=PTS-STARTPTS,setsar=1,fps=30,trim=duration={INTRO_SECONDS:.6f},format=yuv420p,'
        f'fade=t=in:st=0:d=0.25,fade=t=out:st={INTRO_SECONDS-.25:.6f}:d=0.25[intro];'
        '[intro][body]concat=n=2:v=1:a=0[v];'
        f'[{speech_index}:a]asetpts=PTS-STARTPTS,aresample=48000,adelay={round(INTRO_SECONDS*1000)}:all=1,apad=whole_dur={total_seconds:.6f}[voice];'
        f'[{bg_index}:a]asetpts=PTS-STARTPTS,aresample=48000,volume=0.2[bg];'
        f'[{jingle_index}:a]atrim=duration=3,asetpts=PTS-STARTPTS,aresample=48000,volume=0.4[jingle];'
        '[voice][bg][jingle]amix=inputs=3:duration=first:normalize=0,alimiter=limit=0.95[a]'
    )
    # Bound decoder/encoder threads: several looping still images otherwise oversubscribe the host.
    inputs=['-threads','1','-i',str(video.resolve())]
    if child:inputs+=['-loop','1','-t',f'{seconds:.6f}','-framerate','30','-threads','1','-i',str(child.resolve())]
    inputs+=['-threads','1','-i',str(speech.resolve()),
        '-stream_loop','-1','-t',f'{total_seconds:.6f}','-threads','1','-i',str((examples/'audio/ny_music.mp3').resolve()),
        '-threads','1','-i',str((examples/'audio/jingle_bells.mp3').resolve())]
    if child:inputs+=['-loop','1','-t',f'{seconds:.6f}','-framerate','30','-threads','1','-i',str(frame_path.resolve())]
    inputs+=['-loop','1','-t',f'{INTRO_SECONDS:.6f}','-framerate','30','-threads','1','-i',str(intro_path.resolve())]
    await render_process('ffmpeg','-nostdin','-v','error','-y','-filter_complex_threads','1',
        *inputs,'-filter_complex',filters,
        '-map','[v]','-map','[a]','-t',f'{total_seconds:.6f}','-r','30','-c:v','libx264','-threads','2','-preset','fast','-crf','20',
        '-pix_fmt','yuv420p','-c:a','aac','-ar','48000','-ac','2','-movflags','+faststart',str(temporary.resolve()),
        timeout=1800,cwd=str(target.parent.resolve()))
    await asyncio.to_thread(temporary.replace,target)
    return target
