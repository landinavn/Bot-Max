"""Rehearse MAX attachment access using generated fixtures and a dedicated test bot."""
import argparse
import asyncio
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from PIL import Image, ImageDraw

from media_legacy_plan import _protected, _read, _write
from max_client import create_max_bot

TYPES = {"image": "fixture.png", "audio": "fixture.mp3", "video": "fixture.mp4"}
MAX_BYTES = 16 * 1024 * 1024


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


async def _fetch_attachment(bot, http, attachment, hosts):
    kind = _type(attachment)
    url = await _attachment_url(bot, attachment)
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("fixtures", "send", "verify"))
    parser.add_argument("--session", type=Path)
    parser.add_argument("--bot-id", type=int)
    parser.add_argument("--user-id", type=int)
    parser.add_argument("--forward", action="append", default=[])
    parser.add_argument("--cdn-host", action="append", default=[])
    parser.add_argument("--discover-hosts", action="store_true", help="Print only hostnames, without downloading media")
    args = parser.parse_args()
    try:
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
    except Exception as error:
        print(json.dumps({"status": "incomplete", "type": type(error).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
