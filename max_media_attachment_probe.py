"""Probe MAX attachments using generated PNG, MP3 and MP4 fixtures."""
import argparse
import asyncio
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import ssl
import stat
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from urllib.parse import quote, urlsplit
from uuid import uuid4

import httpx
from PIL import Image, ImageDraw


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


async def _fetch_attachment(bot, http, attachment, hosts, *, url=None):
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
        size = 0
        async for part in response.aiter_bytes():
            size += len(part)
            if size > MAX_BYTES:
                return False
            if len(prefix) < 16:
                prefix = (prefix + part)[:16]
        if kind == "image":
            correct = prefix.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")) or prefix[8:12] == b"WEBP"
        elif kind == "video":
            correct = prefix[4:8] == b"ftyp"
        else:
            correct = prefix.startswith((b"ID3", b"OggS", b"RIFF")) or (
                len(prefix) > 1 and prefix[0] == 255 and prefix[1] & 224 == 224)
        return correct and size > 16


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
    if source is not None:
        link = getattr(msg, "link", None)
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


async def _commercial_run(path, pid, admin, bot, http):
    account = await bot.get_me()
    bot_id = getattr(account, "user_id", None)
    if (getattr(account, "username", None) != BOT_USERNAME or getattr(account, "is_bot", None) is not True
            or type(bot_id) is not int or bot_id <= 0 or bot_id == admin):
        raise ProbeError("commercial_bot_identity_mismatch")
    if os.path.lexists(path):
        session = _read(path)
        if (session.get("admin") != admin or session.get("bot_id") != bot_id
                or session.get("phase") not in {"sent", "forwarded"}
                or not re.fullmatch(r"[a-f0-9]{12}", session.get("run", ""))):
            raise ProbeError("previous_write_uncertain_or_identity_changed")
    else:
        if input("Введите SEND для проверки трёх вложений в личном чате администратора: ").strip() != "SEND":
            raise ProbeError("cancelled")
        if _pid() != pid:
            raise ProbeError("service_process_changed")
        run = uuid4().hex[:12]
        session = {"phase": "sending", "admin": admin, "bot_id": bot_id, "run": run, "original": {}, "forwarded": {}}
        with TemporaryDirectory(prefix="botmax-attachment-probe-") as work:
            sources = fixtures(Path(work))
            uploads = {kind: await bot.prepare(kind) for kind in TYPES}
            hosts = _approve_hosts([upload.url for upload in uploads.values()], "max_upload_hosts")
            _write(path, session)
            for kind, file in sources.items():
                attachment = await bot.upload(kind, file, uploads[kind], hosts)
                await asyncio.sleep(2)
                if _pid() != pid:
                    raise ProbeError("service_process_changed")
                text = _synthetic_text(run, kind)
                result = await bot.send_private(text, attachment=attachment)
                mid, chat = _verified_message(result, admin=admin, bot_id=bot_id, text=text, chat=session.get("chat"))
                received = _media(result, kind)
                token = getattr(getattr(received, "payload", None), "token", None)
                if token is not None and token != attachment["payload"]["token"]:
                    raise ProbeError("wrong_attachment_token")
                if mid in session["original"].values():
                    raise ProbeError("duplicate_message_id")
                session["chat"] = chat
                session["original"][kind] = mid
                file.unlink()
                if file.exists():
                    raise ProbeError("synthetic_source_still_present")
                _save(path, session)
        session["phase"] = "sent"
        _save(path, session)

    async def messages(field, *, forwarded=False):
        items = session[field]
        if set(items) != set(TYPES) or len(set(items.values())) != len(TYPES):
            raise ProbeError("incomplete_message_ids")
        media = {}
        for kind, mid in items.items():
            message = await bot.get_message(mid)
            _verified_message(message, admin=admin, bot_id=bot_id, mid=mid, chat=session["chat"],
                              text=_synthetic_text(session["run"], kind, forward=forwarded),
                              source=session["original"][kind] if forwarded else None)
            media[kind] = _media(message, kind, forwarded=forwarded)
        return media

    async def check_downloads(attachments, phase):
        urls = {kind: await _attachment_url(bot, item) for kind, item in attachments.items()}
        if not all(urls.values()):
            raise ProbeError("attachment_preparing_retry_read")
        hosts = _approve_hosts(list(urls.values()), phase)
        return {kind: await _fetch_attachment(bot, http, item, hosts, url=urls[kind])
                for kind, item in attachments.items()}

    originals = await check_downloads(await messages("original"), "max_original_cdn_hosts")
    if all(originals.values()) and session["phase"] == "sent":
        session["phase"] = "forwarding"
        _save(path, session)
        for kind, source in session["original"].items():
            if _pid() != pid:
                raise ProbeError("service_process_changed")
            text = _synthetic_text(session["run"], kind, forward=True)
            result = await bot.send_private(text, source=source)
            mid, _ = _verified_message(result, admin=admin, bot_id=bot_id, text=text, chat=session["chat"], source=source)
            if mid in (*session["original"].values(), *session["forwarded"].values()):
                raise ProbeError("duplicate_message_id")
            session["forwarded"][kind] = mid
            _save(path, session)
        session["phase"] = "forwarded"
        _save(path, session)
    forwarded = (await check_downloads(await messages("forwarded", forwarded=True), "max_forwarded_cdn_hosts")
                 if session["phase"] == "forwarded" else {})
    return {kind: {"after_source_removal": originals[kind], "after_forward": forwarded.get(kind, False)}
            for kind in TYPES}


async def commercial(path):
    pid, admin, token, context = _service_settings()
    answer = input("Введите подтверждённый числовой ID администратора MAX: ").strip()
    if not POSITIVE_ID.fullmatch(answer) or int(answer) != admin:
        raise ProbeError("administrator_id_mismatch")
    with _exclusive_session(path):
        options = dict(timeout=20, verify=context, follow_redirects=False, trust_env=False)
        async with httpx.AsyncClient(**options) as api, httpx.AsyncClient(**options) as media:
            return await _commercial_run(path, pid, admin, CommercialClient(api, token, admin), media)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("fixtures", "send", "verify", "commercial"))
    parser.add_argument("--session", type=Path)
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
            report = asyncio.run(commercial(path))
            print(json.dumps(report, sort_keys=True))
            return 0 if all(all(row.values()) for row in report.values()) else 2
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
