"""Probe MAX attachments using generated PNG, MP3 and MP4 fixtures."""
import argparse
from array import array
import asyncio
from contextlib import contextmanager
from io import BytesIO
import math
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
from PIL import Image, ImageDraw, ImageStat


def create_max_bot(token):
    from max_client import create_max_bot as factory

    return factory(token)

TYPES = {"image": "fixture.png", "audio": "fixture.mp3", "video": "fixture.mp4"}
MAX_BYTES = 16 * 1024 * 1024
RESPONSE_BYTES = 128 * 1024
MAX_ORIGIN = "https://platform-api2.max.ru"
BOT_USERNAME = "se14596751_1_bot"
HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,249}[a-z0-9])?\.[a-z]{2,24}")
POSITIVE_ID = re.compile(r"[1-9][0-9]{0,18}")
SERVICE_SETTINGS = {"MAX_BOT_TOKEN", "ADMIN_USER_ID", "MAX_API_CA_FILE"}
MIME_TYPES = {"image": "image/png", "audio": "audio/mpeg", "video": "video/mp4"}


def _protected(path):
    parent = path.parent
    info = parent.lstat()
    if (not path.is_absolute() or parent.resolve() != parent or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError("Expected protected local directory")


def _secure_read(path, *, owners, limit, permitted=0o600):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in owners or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) & ~permitted):
            raise ValueError("Expected protected local file")
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Local input exceeds limit")
        return data, info


def _read(path):
    _protected(path)
    data, _ = _secure_read(path, owners={os.getuid()}, limit=RESPONSE_BYTES)
    return json.loads(data)


def _write(path, value):
    _protected(path)
    encoded = json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode()
    if len(encoded) > RESPONSE_BYTES:
        raise ValueError("Session exceeds limit")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded + b"\n")
        stream.flush()
        os.fsync(stream.fileno())


def _save(path, value):
    temp = path.with_name("." + uuid4().hex)
    try:
        _write(temp, value)
        os.replace(temp, path)
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temp.unlink(missing_ok=True)


def fixtures(directory):
    image = Image.new("RGB", (192, 128), "#293859")
    ImageDraw.Draw(image).rectangle((25, 30, 165, 100), fill="#e0bc63")
    image.save(directory / TYPES["image"])
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ValueError("FFmpeg is required")
    commands = [
        ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100", "-t", "1",
         "-c:a", "libmp3lame", str(directory / TYPES["audio"])],
        ["-f", "lavfi", "-i", "color=c=blue:s=192x128:r=12", "-t", "1",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
         str(directory / TYPES["video"])],
    ]
    for command in commands:
        subprocess.run([ffmpeg, "-nostdin", "-v", "error", *command], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    return {kind: directory / name for kind, name in TYPES.items()}


def create_max_bot(token):
    from max_client import create_max_bot as factory

    return factory(token)


def _token():
    token = os.environ.get("BOTMAX_TEST_MAX_TOKEN", "").strip()
    if not token or token == os.environ.get("MAX_BOT_TOKEN", "").strip():
        raise ValueError("A separate test bot token is required")
    return token


async def _check_bot(bot, expected_id):
    account = await bot.get_me()
    if expected_id <= 0 or account.user_id != expected_id:
        raise ValueError("Test bot account does not match")


def _type(item):
    value = getattr(item, "type", None)
    return getattr(value, "value", value)


def _message(response):
    return getattr(response, "message", response)


def _confined_url(url, hosts):
    if not isinstance(url, str):
        raise ValueError("MAX did not return a download URL")
    if re.search(r"[\x00-\x20\x7f\\]", url):
        raise ValueError("Malformed MAX attachment URL")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in hosts or parsed.username or parsed.password
            or parsed.port is not None or parsed.fragment):
        raise ValueError("Attachment host is not authorized by the test operator")
    return url


async def _attachment_url(bot, attachment):
    kind = _type(attachment)
    payload = getattr(attachment, "payload", None)
    if kind == "video":
        token = getattr(payload, "token", None) or getattr(attachment, "token", None)
        if not isinstance(token, str) or not token:
            return None
        video = await bot.get_video(token)
        choices = getattr(video, "urls", None)
        url = next((getattr(choices, attr, None) for attr in ("mp4_360", "mp4_480", "mp4_720",
                                                              "mp4_144", "mp4_240", "mp4_1080")
                    if getattr(choices, attr, None)), None)
    else:
        url = getattr(payload, "url", None)
    return url


async def _fetch_attachment(bot, http, attachment, hosts, *, url=None, synthetic=False):
    kind = _type(attachment)
    url = url or await _attachment_url(bot, attachment)
    if not url:
        return False
    async with http.stream("GET", _confined_url(url, hosts)) as response:
        if response.status_code != 200:
            return False
        content_type = response.headers.get("content-type", "").split(";", 1)[0].lower()
        if not (content_type.startswith(kind + "/") or content_type == "application/octet-stream"):
            return False
        prefix = b""
        data = bytearray() if synthetic else None
        size = 0
        async for part in response.aiter_bytes():
            size += len(part)
            if size > MAX_BYTES:
                return False
            if len(prefix) < 16:
                prefix = (prefix + part)[:16]
            if data is not None:
                data.extend(part)
        if kind == "image":
            correct = prefix.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")) or prefix[8:12] == b"WEBP"
        elif kind == "video":
            correct = prefix[4:8] == b"ftyp"
        else:
            correct = prefix.startswith((b"ID3", b"OggS", b"RIFF")) or (
                len(prefix) > 1 and prefix[0] == 255 and prefix[1] & 224 == 224)
        return correct and size > 16 and (data is None or await asyncio.to_thread(_synthetic_content, kind, data))


async def send(args):
    from maxapi.enums.upload_type import UploadType
    from maxapi.types import InputMedia

    if args.user_id is None or args.user_id <= 0:
        raise ValueError("Dedicated test recipient required")
    _protected(args.session)
    run = uuid4().hex[:12]
    # Reserve the session first to prevent accidental repeated sending after a failure.
    _write(args.session, {"complete": False, "run": run})
    original = {}
    async with create_max_bot(_token()) as bot:
        await _check_bot(bot, args.bot_id)
        with TemporaryDirectory(prefix="botmax-attachment-probe-") as work:
            for kind, path in fixtures(Path(work)).items():
                media = await bot.upload_media(InputMedia(path=str(path), type=UploadType(kind)))
                if _type(media) != kind or not getattr(getattr(media, "payload", None), "token", None):
                    raise ValueError("Unexpected upload response")
                result = _message(await bot.send_message(
                    user_id=args.user_id, text=f"Синтетический тест MAX {run} {kind}", attachments=[media]))
                mid = getattr(getattr(result, "body", None), "mid", None)
                if not isinstance(mid, str) or not mid:
                    raise ValueError("MAX did not return the message ID")
                original[kind] = mid
                path.unlink()
                if path.exists():
                    raise ValueError("Synthetic source is still present")
    temp = args.session.with_name("." + uuid4().hex + ".json")
    try:
        _write(temp, {"complete": True, "run": run, "bot_id": args.bot_id, "user_id": args.user_id,
                      "original": original})
        os.replace(temp, args.session)
    finally:
        temp.unlink(missing_ok=True)
    return {"sent": len(original), "synthetic_sources_removed": len(original)}


async def verify(args):
    session = _read(args.session)
    if session.get("complete") is not True or session.get("bot_id") != args.bot_id:
        raise ValueError("Test session is incomplete")
    if not args.discover_hosts and (not args.cdn_host or any(
            not re.fullmatch(r"[a-z0-9][a-z0-9.-]+", h) for h in args.cdn_host)):
        raise ValueError("An exact allowlist of MAX media hosts is required")
    originals = session["original"]
    forwards = dict(pair.split("=", 1) for pair in args.forward)
    if set(originals) != TYPES.keys() or (args.forward and (set(forwards) != TYPES.keys()
            or len(args.forward) != len(TYPES) or len(set(forwards.values())) != len(TYPES))):
        raise ValueError("Forward each original fixture exactly once")
    results = {}
    detected_hosts = set()
    async with create_max_bot(_token()) as bot, httpx.AsyncClient(
            timeout=15, follow_redirects=False, trust_env=False) as http:
        await _check_bot(bot, args.bot_id)
        saved_messages = {kind: await bot.get_message(mid) for kind, mid in originals.items()}
        chat_ids = {message.recipient.chat_id for message in saved_messages.values()}
        if len(chat_ids) != 1 or None in chat_ids or any(
                message.recipient.chat_type != "dialog" or message.recipient.user_id != session["user_id"]
                or getattr(message.sender, "user_id", None) != args.bot_id for message in saved_messages.values()):
            raise ValueError("Original messages do not match the test dialog")
        chat_id = next(iter(chat_ids))
        if forwards:
            candidates = [await bot.get_message(mid) for mid in forwards.values()]
        else:
            candidates = (await bot.get_messages(chat_id=chat_id, count=50)).messages
        for kind, mid in originals.items():
            original = saved_messages[kind]
            matches = [item for item in candidates if item.recipient.chat_type == "dialog"
                       and item.recipient.chat_id == chat_id
                       and getattr(item.sender, "user_id", None) == session["user_id"]
                       and _type(item.link) == "forward"
                       and getattr(item.link.message, "mid", None) == mid
                       and (not forwards or item.body.mid == forwards[kind])]
            if len(matches) != 1:
                raise ValueError("Forward exactly once in the test dialog")
            forward = matches[0]
            link = forward.link
            results[kind] = {}
            for label, message in (("after_source_removal", original), ("after_forward", forward)):
                body = getattr(message, "body", None)
                attachments = getattr(body, "attachments", None) or []
                if label == "after_forward" and not attachments:
                    attachments = getattr(link.message, "attachments", None) or []
                media = next((item for item in attachments if _type(item) == kind), None)
                if args.discover_hosts:
                    url = await _attachment_url(bot, media) if media else None
                    host = urlsplit(url).hostname if url else None
                    if not host or not re.fullmatch(r"[a-z0-9][a-z0-9.-]+", host):
                        raise ValueError("An attachment host could not be determined")
                    _confined_url(url, {host})
                    detected_hosts.add(host)
                else:
                    results[kind][label] = bool(media and await _fetch_attachment(bot, http, media, set(args.cdn_host)))
    return {"reported_hosts": sorted(detected_hosts)} if args.discover_hosts else results


class ProbeError(ValueError):
    """Fixed labels only. Never include a response, URL, token or identifier."""


def _pid():
    output = subprocess.run(
        ["/usr/bin/systemctl", "show", "botmax.service", "--property=MainPID", "--value"],
        check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5,
    ).stdout.strip()
    if not POSITIVE_ID.fullmatch(output):
        raise ProbeError("botmax_inactive")
    return int(output)


def _service_settings():
    from dotenv import dotenv_values
    from io import StringIO

    pid = _pid()
    proc = Path("/proc") / str(pid)
    work = (proc / "cwd").resolve(strict=True)
    if work != Path("/root/Bot-Max"):
        raise ProbeError("unexpected_service_directory")
    names = {name.encode() for name in SERVICE_SETTINGS}
    effective = {}
    for entry in (proc / "environ").read_bytes().split(b"\0"):
        key, separator, value = entry.partition(b"=")
        if separator and key in names:
            effective[key.decode()] = value.decode()
    dotenv = work / ".env"
    if not {"MAX_BOT_TOKEN", "ADMIN_USER_ID"} <= effective.keys() or (
        "MAX_API_CA_FILE" not in effective and os.path.lexists(dotenv)
    ):
        data, info = _secure_read(dotenv, owners={0, proc.stat().st_uid}, limit=128 * 1024, permitted=0o644)
        # EnvironmentFile values in /proc win, just as in Config.from_env.
        # Only trust .env fallbacks if they predate this running process.
        fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
        process_age = time.clock_gettime(time.CLOCK_BOOTTIME) - int(fields[19]) / os.sysconf("SC_CLK_TCK")
        if max(info.st_mtime, info.st_ctime) > time.time() - process_age:
            raise ProbeError("dotenv_changed_after_service_start")
        values = dotenv_values(stream=StringIO(data.decode()), interpolate=False)
        for name in SERVICE_SETTINGS - effective.keys():
            value = values.get(name)
            if value is not None:
                if "${" in value:
                    raise ProbeError("unverified_dotenv_interpolation")
                effective[name] = value
    if _pid() != pid:
        raise ProbeError("service_process_changed")
    admin = effective.get("ADMIN_USER_ID", "").strip()
    token = effective.get("MAX_BOT_TOKEN", "").strip()
    if not POSITIVE_ID.fullmatch(admin) or not token or re.search(r"[\x00-\x20\x7f]", token):
        raise ProbeError("service_credentials_unavailable")
    ca = effective.get("MAX_API_CA_FILE", "").strip()
    if ca:
        path = Path(ca)
        if not path.is_absolute():
            path = work / path
        context = ssl.create_default_context()
        context.load_verify_locations(cafile=path)
    else:
        context = ssl.create_default_context()
    return pid, int(admin), token, context


def _cdn(url):
    host = urlsplit(url).hostname
    if not host or not HOST.fullmatch(host) or ".." in host:
        raise ProbeError("invalid_max_media_host")
    _confined_url(url, {host})
    return host


def _approve_hosts(urls, prompt):
    hosts = {_cdn(url) for url in urls}
    print(json.dumps({prompt: sorted(hosts)}), flush=True)
    answer = set(input("Сверьте хосты MAX и введите их через пробел: ").strip().lower().split())
    if not hosts or hosts != answer:
        raise ProbeError("max_media_hosts_not_confirmed")
    return hosts


def _object(data):
    return json.loads(data, object_hook=lambda obj: SimpleNamespace(**obj))


class CommercialClient:
    """No client retries, authenticated redirects, proxy settings or polling."""

    def __init__(self, http, token, admin):
        self.http, self.token, self.admin = http, token, admin

    async def _reply(self, method, url, *, signed=False, **kwargs):
        headers = {"Authorization": self.token} if signed else {}
        async with self.http.stream(method, url, headers=headers, **kwargs) as reply:
            if not 200 <= reply.status_code < 300:
                raise ProbeError("max_http_" + str(reply.status_code))
            body = bytearray()
            async for chunk in reply.aiter_bytes():
                body.extend(chunk)
                if len(body) > RESPONSE_BYTES:
                    raise ProbeError("max_response_oversized")
        return body

    async def api(self, method, path, **kwargs):
        return _object(await self._reply(method, MAX_ORIGIN + path, signed=True, **kwargs))

    async def get_me(self):
        return await self.api("GET", "/me")

    async def get_message(self, mid):
        return await self.api("GET", "/messages/" + quote(mid, safe=""))

    async def get_video(self, token):
        return await self.api("GET", "/videos/" + quote(token, safe=""))

    async def get_chat(self, chat):
        return await self.api("GET", "/chats/" + str(chat))

    async def dialog_messages(self, chat):
        # Never request updates or list the bot's chats.
        data = await self.api("GET", "/messages", params={"chat_id": chat, "count": 50})
        if not isinstance(getattr(data, "messages", None), list) or len(data.messages) > 50:
            raise ProbeError("unexpected_dialog_history")
        return data.messages

    async def prepare(self, kind):
        return await self.api("POST", "/uploads", params={"type": kind})

    async def upload(self, kind, path, target, hosts):
        data = path.read_bytes()
        if not 16 < len(data) <= MAX_BYTES:
            raise ProbeError("synthetic_fixture_bad_size")
        raw = await self._reply("POST", _confined_url(target.url, hosts),
                                files={"data": (TYPES[kind], data, MIME_TYPES[kind])})
        if kind == "image":
            photos = json.loads(raw)["photos"]
            if not isinstance(photos, dict) or len(photos) != 1:
                raise ProbeError("unexpected_image_upload_response")
            token = next(iter(photos.values())).get("token")
        else:
            token = getattr(target, "token", None)
        if not isinstance(token, str) or not token or len(token) > 4096:
            raise ProbeError("missing_attachment_token")
        return {"type": kind, "payload": {"token": token}}

    async def send_private(self, text, *, attachment=None, source=None):
        data = {"text": text, "notify": False}
        if attachment is not None:
            data["attachments"] = [attachment]
        if source is not None:
            data["link"] = {"type": "forward", "mid": source}
        return _message(await self.api("POST", "/messages", params={"user_id": self.admin,
                                                                  "disable_link_preview": "true"}, json=data))


def _verified_message(msg, *, admin, bot_id, text, mid=None, chat=None, source=None):
    recipient, body = getattr(msg, "recipient", None), getattr(msg, "body", None)
    if (getattr(recipient, "user_id", None) != admin or getattr(recipient, "chat_type", None) != "dialog"
            or type(getattr(recipient, "chat_id", None)) is not int
            or (chat is not None and recipient.chat_id != chat)
            or getattr(getattr(msg, "sender", None), "user_id", None) != bot_id):
        raise ProbeError("wrong_message_dialog")
    actual_mid = getattr(body, "mid", None)
    if (not isinstance(actual_mid, str) or not actual_mid or len(actual_mid) > 250 or
            (mid is not None and mid != actual_mid) or getattr(body, "text", None) != text):
        raise ProbeError("unexpected_message")
    link = getattr(msg, "link", None)
    if source is None and link is not None:
        raise ProbeError("unexpected_message_link")
    if source is not None:
        sender = getattr(getattr(link, "sender", None), "user_id", None)
        origin_chat = getattr(link, "chat_id", None)
        if (_type(link) != "forward" or getattr(getattr(link, "message", None), "mid", None) != source
                or actual_mid == source or sender not in (None, bot_id) or origin_chat not in (None, recipient.chat_id)):
            raise ProbeError("unverified_forward")
    return actual_mid, recipient.chat_id


def _synthetic_text(run, kind, *, forward=False):
    return f"Синтетический тест MAX {run} {kind}" + (" — пересылка" if forward else "")


def _media(message, kind, *, forwarded=False):
    attachments = getattr(message.body, "attachments", None) or []
    if not attachments and forwarded:
        attachments = getattr(message.link.message, "attachments", None) or []
    if len(attachments) != 1 or _type(attachments[0]) != kind:
        raise ProbeError("unexpected_message_attachment")
    return attachments[0]


@contextmanager
def _exclusive_session(path):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    _protected(path)
    fd = os.open(path.parent / "probe.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_nlink != 1:
            raise ProbeError("unsafe_probe_lock")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)




def _image_matches(data):
    with Image.open(BytesIO(data), formats=("PNG", "JPEG", "WEBP")) as img:
        width, height = img.size
        if not (32 <= width <= 4096 and 32 <= height <= 4096 and abs(width / height - 1.5) <= .08):
            return False
        small = img.convert("RGB").resize((24, 16))
    samples = (((5, 6, 19, 10), (224, 188, 99)), ((0, 0, 24, 2), (41, 56, 89)),
               ((0, 14, 24, 16), (41, 56, 89)), ((0, 5, 2, 11), (41, 56, 89)),
               ((22, 5, 24, 11), (41, 56, 89)))
    return all(
        all(abs(actual - value) < 26 for actual, value in zip(ImageStat.Stat(small.crop(box)).mean, rgb))
        for box, rgb in samples
    )


def _synthetic_content(kind, data):
    """Match the known probe pattern even when MAX re-encodes the upload."""
    if kind == "image":
        return _image_matches(data)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise ProbeError("ffmpeg_required_for_attachment_verification")
    if kind == "audio":
        container = ("ogg" if data.startswith(b"OggS") else "wav" if data.startswith(b"RIFF") else "mp3")
        output = ("-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le")
    else:
        container = "mov"
        output = ("-map", "0:v:0", "-vf", "fps=8,scale=12:8", "-pix_fmt", "rgb24", "-f", "rawvideo")
    with TemporaryDirectory(prefix="botmax-probe-verify-") as work:
        source = Path(work) / "fixture"
        source.write_bytes(data)
        result = subprocess.run(
            [ffmpeg, "-nostdin", "-v", "error", "-max_alloc", "67108864", "-threads", "1",
             "-protocol_whitelist", "file,pipe", "-f", container, "-i", str(source), "-t", "1.5", *output, "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=12, check=False,
        )
    if result.returncode:
        return False
    if kind == "video":
        pixels = result.stdout
        frame = 12 * 8 * 3
        if len(pixels) % frame or not 5 * frame <= len(pixels) <= 10 * frame:
            return False
        for start in range(0, len(pixels), frame):
            for x, y in ((4, 3), (6, 4), (7, 5)):
                offset = start + (12 * y + x) * 3
                r, g, b = pixels[offset:offset + 3]
                if r > 45 or g > 55 or b < 155:
                    return False
        return True
    samples = array("h", result.stdout)
    if sys.byteorder != "little":
        samples.byteswap()
    if not 6400 <= len(samples) <= 10800:
        return False
    # The central 0.6 seconds contain an uninterrupted 440 Hz tone.
    samples = samples[800:5600]
    unit = math.tau * 440 / 8000
    energy = sum(x * x for x in samples)
    real = sum(x * math.cos(i * unit) for i, x in enumerate(samples))
    imag = sum(x * math.sin(i * unit) for i, x in enumerate(samples))
    return energy >= 10000 * len(samples) and 2 * (real * real + imag * imag) > .85 * len(samples) * energy


def _validate_session(session, admin, bot_id):
    phases = {"sending", "sent", "forwarding", "forwarded"}
    if (session.get("admin") != admin or session.get("bot_id") != bot_id
            or session.get("phase") not in phases or not re.fullmatch(r"[a-f0-9]{12}", session.get("run", ""))):
        raise ProbeError("previous_write_uncertain_or_identity_changed")
    mids = []
    for field in ("original", "forwarded"):
        values = session.get(field)
        if (not isinstance(values, dict) or set(values) - TYPES.keys()
                or any(not isinstance(mid, str) or not mid or len(mid) > 250 for mid in values.values())):
            raise ProbeError("invalid_session_messages")
        mids.extend(values.values())
    if len(set(mids)) != len(mids) or set(session["forwarded"]) - session["original"].keys():
        raise ProbeError("invalid_session_messages")
    pending = session.get("pending")
    if pending is not None and (not isinstance(pending, list) or len(pending) != 2 or pending[0] not in (
        "original", "forwarded"
    ) or pending[1] not in TYPES or pending[1] in session[pending[0]]):
        raise ProbeError("invalid_pending_write")
    return session


async def _recover_chat(bot, session, path, pid):
    if type(session.get("chat")) is int:
        return
    scope = dict(admin=session["admin"], bot_id=session["bot_id"])
    if session["original"]:
        kind, mid = next(iter(session["original"].items()))
        message = await bot.get_message(mid)
        _, session["chat"] = _verified_message(message, **scope, mid=mid,
                                                text=_synthetic_text(session["run"], kind))
        _save(path, session)
        return
    answer = input("ID личного диалога, если известен. Enter — определить его одним служебным текстом: ").strip()
    if answer:
        if not re.fullmatch(r"-?[1-9][0-9]{0,18}", answer):
            raise ProbeError("invalid_dialog_id")
        chat = await bot.get_chat(int(answer))
        peer = getattr(chat, "dialog_with_user", None)
        if (getattr(chat, "type", None) != "dialog" or getattr(chat, "chat_id", None) != int(answer)
                or getattr(peer, "user_id", None) != session["admin"]):
            raise ProbeError("wrong_message_dialog")
        session["chat"] = int(answer)
    else:
        if session.get("locator_attempt"):
            raise ProbeError("dialog_locator_uncertain_provide_chat_id")
        if _pid() != pid:
            raise ProbeError("service_process_changed")
        session["locator_attempt"] = True
        _save(path, session)
        text = f"Синтетический тест MAX {session['run']} — восстановление проверки"
        message = await bot.send_private(text)
        _, session["chat"] = _verified_message(message, **scope, text=text)
        if getattr(message.body, "attachments", None):
            raise ProbeError("unexpected_locator_attachment")
    _save(path, session)


def _message_attachment(message, session, kind, *, forwarded=False, mid=None):
    if forwarded and kind not in session["original"]:
        raise ProbeError("forward_without_original")
    source = session["original"].get(kind) if forwarded else None
    text = _synthetic_text(session["run"], kind, forward=forwarded)
    confirmed, chat = _verified_message(message, admin=session["admin"], bot_id=session["bot_id"],
                                        chat=session.get("chat"), text=text, mid=mid, source=source)
    if forwarded and getattr(message.link.message, "text", None) != _synthetic_text(session["run"], kind):
        raise ProbeError("unverified_forward_source")
    return confirmed, chat, _media(message, kind, forwarded=forwarded)


async def _recover_pending(bot, session, path, pid):
    # The old script issued sequential sends and stopped before the next kind
    # whenever an acknowledgement check failed.
    if "pending" not in session and session["phase"] in ("sending", "forwarding"):
        field = "original" if session["phase"] == "sending" else "forwarded"
        kind = next((kind for kind in TYPES if kind not in session[field]), None)
        session["pending"] = [field, kind] if kind is not None else None
        _save(path, session)
    if not session.get("pending"):
        return
    await _recover_chat(bot, session, path, pid)
    candidates = await bot.dialog_messages(session["chat"])
    field, pending = session["pending"]
    marks = {_synthetic_text(session["run"], kind, forward=section == "forwarded"): (section, kind)
             for section in ("original", "forwarded") for kind in TYPES}
    found = {}
    for message in candidates:
        body = getattr(message, "body", None)
        mark = marks.get(getattr(body, "text", None))
        if mark is None:
            continue
        if mark in found:
            raise ProbeError("duplicate_session_messages")
        section, kind = mark
        expected = session[section].get(kind)
        if expected is None and mark != (field, pending):
            raise ProbeError("unexpected_session_message")
        mid, _, _ = _message_attachment(message, session, kind, forwarded=section == "forwarded", mid=expected)
        found[mark] = mid
    mid = found.get((field, pending))
    known = {*session["original"].values(), *session["forwarded"].values()}
    if not mid:
        raise ProbeError("previous_write_uncertain_no_message_found")
    if mid in known:
        raise ProbeError("duplicate_message_id")
    session[field][pending] = mid
    session["pending"] = None
    _save(path, session)


async def _checked_downloads(bot, http, session, field, kinds, label):
    if not kinds:
        return {}
    media, urls = {}, {}
    for kind in kinds:
        mid = session[field][kind]
        saved = await bot.get_message(mid)
        _, _, media[kind] = _message_attachment(saved, session, kind, forwarded=field == "forwarded", mid=mid)
        urls[kind] = await _attachment_url(bot, media[kind])
        if not urls[kind]:
            raise ProbeError("attachment_preparing_retry_read")
    hosts = _approve_hosts(list(urls.values()), label)
    return {kind: await _fetch_attachment(bot, http, media[kind], hosts, url=urls[kind], synthetic=True)
            for kind in kinds}


async def _record_send(path, session, pid, bot, kind, *, attachment=None, source=None):
    field = "forwarded" if source is not None else "original"
    known = {*session["original"].values(), *session["forwarded"].values()}
    if session.get("pending") or kind in session[field] or _pid() != pid:
        raise ProbeError("unsafe_session_write")
    session["pending"] = [field, kind]
    _save(path, session)
    text = _synthetic_text(session["run"], kind, forward=source is not None)
    result = await bot.send_private(text, attachment=attachment, source=source)
    mid, chat, _ = _message_attachment(result, session, kind, forwarded=source is not None)
    if mid in known:
        raise ProbeError("duplicate_message_id")
    session["chat"] = chat
    session[field][kind] = mid
    session["pending"] = None
    _save(path, session)


async def _commercial_run(path, pid, admin, bot, http, *, resume=False):
    account = await bot.get_me()
    bot_id = getattr(account, "user_id", None)
    if (getattr(account, "username", None) != BOT_USERNAME or getattr(account, "is_bot", None) is not True
            or type(bot_id) is not int or bot_id <= 0 or bot_id == admin):
        raise ProbeError("commercial_bot_identity_mismatch")
    existing = os.path.lexists(path)
    if existing:
        session = _validate_session(_read(path), admin, bot_id)
        if resume and input("Введите RESUME для продолжения сохранённой проверки: ").strip() != "RESUME":
            raise ProbeError("cancelled")
        await _recover_pending(bot, session, path, pid)
    else:
        if resume:
            raise ProbeError("no_saved_session")
        if input("Введите SEND для проверки трёх вложений в личном чате администратора: ").strip() != "SEND":
            raise ProbeError("cancelled")
        session = {"phase": "sending", "admin": admin, "bot_id": bot_id, "run": uuid4().hex[:12],
                   "original": {}, "forwarded": {}, "pending": None}
    if resume:
        session["skip_image_forward"] = True
        if "image" not in session["original"]:
            raise ProbeError("original_image_not_recovered")
        _save(path, session)
    recovered = {}
    if existing:
        recovered = await _checked_downloads(bot, http, session, "original", tuple(session["original"]),
                                              "max_recovered_cdn_hosts")
        if not all(recovered.values()):
            raise ProbeError("recovered_attachment_not_verified")
    missing = tuple(kind for kind in TYPES if kind not in session["original"])
    if missing:
        if _pid() != pid:
            raise ProbeError("service_process_changed")
        session["phase"] = "sending"
        with TemporaryDirectory(prefix="botmax-attachment-probe-") as work:
            sources = fixtures(Path(work))
            uploads = {kind: await bot.prepare(kind) for kind in missing}
            hosts = _approve_hosts([upload.url for upload in uploads.values()], "max_upload_hosts")
            for kind in missing:
                attachment = await bot.upload(kind, sources[kind], uploads[kind], hosts)
                await asyncio.sleep(2)
                await _record_send(path, session, pid, bot, kind, attachment=attachment)
                sources[kind].unlink()
    session["phase"] = "sent"
    _save(path, session)
    if missing:
        recovered.update(await _checked_downloads(bot, http, session, "original", missing, "max_original_cdn_hosts"))
    forward_kinds = tuple(kind for kind in TYPES if kind != "image" or not session.get("skip_image_forward")
                          or "image" in session["forwarded"])
    if all(recovered.values()):
        session["phase"] = "forwarding"
        _save(path, session)
        for kind in forward_kinds:
            if kind not in session["forwarded"]:
                await _record_send(path, session, pid, bot, kind, source=session["original"][kind])
        session["phase"] = "forwarded"
        _save(path, session)
    forwarded = await _checked_downloads(bot, http, session, "forwarded", tuple(session["forwarded"]),
                                        "max_forwarded_cdn_hosts")
    return {kind: {"after_source_removal": recovered[kind],
                   "after_forward": forwarded.get(kind, False) if kind in forward_kinds else "skipped"}
            for kind in TYPES}


async def commercial(path, *, resume=False):
    pid, admin, token, context = _service_settings()
    answer = input("Введите подтверждённый числовой ID администратора MAX: ").strip()
    if not POSITIVE_ID.fullmatch(answer) or int(answer) != admin:
        raise ProbeError("administrator_id_mismatch")
    with _exclusive_session(path):
        options = dict(timeout=20, verify=context, follow_redirects=False, trust_env=False)
        async with httpx.AsyncClient(**options) as api, httpx.AsyncClient(**options) as media:
            return await _commercial_run(path, pid, admin, CommercialClient(api, token, admin), media, resume=resume)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("fixtures", "send", "verify", "commercial"))
    parser.add_argument("--session", type=Path)
    parser.add_argument("--resume", action="store_true", help="Recover the existing commercial session without forwarding its image")
    parser.add_argument("--bot-id", type=int)
    parser.add_argument("--user-id", type=int)
    parser.add_argument("--forward", action="append", default=[])
    parser.add_argument("--cdn-host", action="append", default=[])
    parser.add_argument("--discover-hosts", action="store_true", help="Print only hostnames, without downloading media")
    args = parser.parse_args()
    try:
        if args.action == "commercial":
            if args.bot_id is not None or args.user_id is not None or args.forward or args.cdn_host or args.discover_hosts:
                raise ProbeError("test_mode_arguments_not_allowed")
            path = args.session or Path("/var/tmp") / f"botmax-attachment-probe-{os.getuid()}" / "session.json"
            report = asyncio.run(commercial(path, resume=args.resume))
            print(json.dumps(report, sort_keys=True))
            return 0 if all(row["after_source_removal"] is True and row["after_forward"] in (True, "skipped")
                            for row in report.values()) else 2
        if args.resume:
            raise ProbeError("resume_requires_commercial_mode")
        if args.action == "fixtures":
            with TemporaryDirectory() as work:
                files = fixtures(Path(work))
                print(json.dumps({kind: file.stat().st_size for kind, file in files.items()}, sort_keys=True))
            return 0
        if args.bot_id is None or args.session is None:
            raise ValueError("A test bot ID and a protected session path are required")
        report = asyncio.run(send(args) if args.action == "send" else verify(args))
        print(json.dumps(report, sort_keys=True))
        if args.action == "verify" and not args.discover_hosts:
            return 0 if all(all(row.values()) for row in report.values()) else 2
        return 0
    except ProbeError as error:
        print(json.dumps({"status": "incomplete", "reason": str(error)}))
        return 2
    except Exception as error:
        print(json.dumps({"status": "incomplete", "type": type(error).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
